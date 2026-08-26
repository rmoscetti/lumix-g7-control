"""
Lumix G7 Vision — Setup tool

Provides the operator-facing preparation workflow that establishes the fixed
camera and scene conditions used by later optimization and acquisition stages.
The setup workspace retains the reference JPEG, an annotated ROI preview, and
one canonical ``setup.json`` containing focal length, Kelvin white balance, and
ROI geometry.

Setup does not create an experiment or acquire definitive experiment RAW data.
Its purpose is to freeze framing, focus, zoom, white balance, and analysis
geometry so subsequent tools can reuse the same documented acquisition context.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from lumix_g7 import (
    FocusPosition,
    LumixCamera,
    PictureQualitySetting,
    WHITE_BALANCE_TEMPERATURE_MAX,
    WHITE_BALANCE_TEMPERATURE_MIN,
    WHITE_BALANCE_TEMPERATURE_STEP,
)
from lumix_g7.acquisition import FocalLengthMeasurement, measure_focal_length
from lumix_g7.roi import AnalysisRoi


def draw_roi_on_jpeg(
    input_path: Path,
    roi: AnalysisRoi,
    output_path: Path,
) -> None:
    """Create an annotated ROI preview without modifying the source JPEG.
    
    The output is written to a distinct file, and the ROI dimensions must match the
    actual image dimensions. Annotation sizes scale with image resolution so the
    preview remains readable across different JPEG sizes.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError("Pillow required for JPEG annotation") from exc
    if os.path.normcase(os.path.realpath(input_path)) == os.path.normcase(
        os.path.realpath(output_path)
    ):
        raise ValueError(
            "output path must not be the input JPEG; refusing to overwrite "
            "the original"
        )
    image = Image.open(input_path)
    image.load()
    image = image.convert("RGB")
    if (roi.image_width, roi.image_height) != image.size:
        raise ValueError(
            f"ROI image size {roi.image_width}x{roi.image_height} does not "
            f"match the JPEG size {image.width}x{image.height}"
        )
    layout = _layout_for(image.width, image.height)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=layout.font_size)

    box = (roi.left, roi.top, roi.right, roi.bottom)
    draw.rectangle(box, outline="red", width=layout.outline)

    for corner, text in (
        ("TL", f"TL ({roi.left}, {roi.top})"),
        ("TR", f"TR ({roi.right}, {roi.top})"),
        ("BR", f"BR ({roi.right}, {roi.bottom})"),
        ("BL", f"BL ({roi.left}, {roi.bottom})"),
    ):
        _draw_vertex_label(
            draw, corner, text, font, layout, roi, image.width, image.height
        )

    _draw_info_panel(draw, font, layout, roi)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(output_path, format="JPEG")


class _Layout:
    """Resolution-scaled drawing parameters for the annotated ROI preview."""
    __slots__ = ("font_size", "halo", "outline", "padding")

    def __init__(self, font_size, halo, outline, padding):
        self.font_size = font_size
        self.halo = halo
        self.outline = outline
        self.padding = padding


def _layout_for(image_width: int, image_height: int) -> _Layout:
    """Return annotation dimensions scaled to the JPEG resolution."""
    font_size = max(16, min(56, round(10 * image_width / 1000)))
    return _Layout(
        font_size=font_size,
        halo=max(1, round(font_size / 16)),
        outline=max(3, round(font_size / 7)),
        padding=max(6, round(font_size / 3)),
    )


def _draw_vertex_label(draw, corner, text, font, layout, roi, width, height):
    text_w, text_h = draw.textbbox((0, 0), text, font=font)[2:]
    margin = layout.padding
    if corner == "TL":
        x, y = roi.left + margin, roi.top + margin
    elif corner == "TR":
        x, y = roi.right - text_w - margin, roi.top + margin
    elif corner == "BR":
        x, y = roi.right - text_w - margin, roi.bottom - text_h - margin
    else:
        x, y = roi.left + margin, roi.bottom - text_h - margin
    x = max(0, min(x, width - text_w))
    y = max(0, min(y, height - text_h))
    _text_halo(draw, (x, y), text, font, layout.halo)


def _draw_info_panel(draw, font, layout, roi):
    lines = [
        f"image size: {roi.image_width} x {roi.image_height}",
        "ROI:",
        f"    left={roi.left}",
        f"    top={roi.top}",
        f"    right={roi.right}",
        f"    bottom={roi.bottom}",
        "normalized:",
        f"    left={roi.left_norm:g}",
        f"    top={roi.top_norm:g}",
        f"    right={roi.right_norm:g}",
        f"    bottom={roi.bottom_norm:g}",
    ]
    spacing = max(2, round(layout.font_size / 12))
    max_w = max(draw.textbbox((0, 0), line, font=font)[2] for line in lines)
    line_h = draw.textbbox((0, 0), lines[0], font=font)[3]
    panel_w, panel_h = max_w + 2 * layout.padding, line_h * len(lines) + spacing * (
        len(lines) - 1
    ) + 2 * layout.padding
    draw.rectangle((0, 0, panel_w, panel_h), fill="black")
    draw.multiline_text(
        (layout.padding, layout.padding),
        "\n".join(lines),
        font=font,
        fill="white",
        spacing=spacing,
    )


def _text_halo(draw, xy, text, font, halo):
    """Draw high-contrast text that remains readable on light or dark regions."""
    draw.text(xy, text, font=font, fill="white", stroke_width=halo, stroke_fill="black")

SETUP_FILENAME = "setup.json"
SETUP_JPEG_FILENAME = "setup.jpg"
SETUP_ROI_JPEG_FILENAME = "setup_roi.jpg"

FOCUS_CENTER_X = 500
FOCUS_CENTER_Y = 500
FOCUS_CONFIRMATION_TOLERANCE = 1

_ROI_KEYS = frozenset(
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
    }
)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_focal(value) -> float:
    if isinstance(value, bool):
        raise TypeError("focal_length_mm must be a number, not bool")
    if not isinstance(value, (int, float)):
        raise TypeError("focal_length_mm must be a number")
    if not math.isfinite(float(value)):
        raise ValueError("focal_length_mm must be finite")
    fv = float(value)
    if fv <= 0:
        raise ValueError("focal_length_mm must be > 0")
    return fv


def _validate_wb(value) -> int:
    if isinstance(value, bool):
        raise TypeError("white_balance_kelvin must be an int, not bool")
    if not isinstance(value, int):
        raise TypeError("white_balance_kelvin must be an int")
    if not (WHITE_BALANCE_TEMPERATURE_MIN <= value <= WHITE_BALANCE_TEMPERATURE_MAX):
        raise ValueError(
            f"white_balance_kelvin must be between {WHITE_BALANCE_TEMPERATURE_MIN} "
            f"and {WHITE_BALANCE_TEMPERATURE_MAX}"
        )
    if value % WHITE_BALANCE_TEMPERATURE_STEP != 0:
        raise ValueError(
            f"white_balance_kelvin must be a multiple of {WHITE_BALANCE_TEMPERATURE_STEP}"
        )
    return value


def _validate_roi_instance(roi) -> AnalysisRoi:
    if not isinstance(roi, AnalysisRoi):
        raise TypeError("roi must be an AnalysisRoi instance")
    return roi


def _canonical_payload_from_dict(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    allowed = {"focal_length_mm", "white_balance_kelvin", "roi"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(f"payload contains unexpected keys: {unknown}")
    missing = sorted(allowed - set(payload))
    if missing:
        raise ValueError(f"payload is missing keys: {missing}")
    focal = _validate_focal(payload["focal_length_mm"])
    wb = _validate_wb(payload["white_balance_kelvin"])
    roi_block = payload["roi"]
    if not isinstance(roi_block, dict):
        raise ValueError("roi must be an object")
    # The ROI schema is exact so geometry cannot be reconstructed from partial metadata.
    if set(roi_block) != _ROI_KEYS:
        missing_roi = sorted(_ROI_KEYS - set(roi_block))
        if missing_roi:
            raise ValueError(f"roi is missing keys: {missing_roi}")
        unknown_roi = sorted(set(roi_block) - _ROI_KEYS)
        if unknown_roi:
            raise ValueError(f"roi contains unexpected keys: {unknown_roi}")
        raise ValueError(f"roi must contain exactly keys {sorted(_ROI_KEYS)}")
    # Pixel geometry uses exact integer coordinates; booleans are not accepted as integers.
    for name in ("image_width", "image_height", "left", "top", "right", "bottom"):
        value = roi_block[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"roi.{name} must be an integer")
    # Normalized geometry must remain finite and numeric.
    for name in ("left_norm", "top_norm", "right_norm", "bottom_norm"):
        value = roi_block[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"roi.{name} must be a number")
        if not math.isfinite(float(value)):
            raise ValueError(f"roi.{name} must be finite")
    # ``AnalysisRoi`` remains authoritative for the pixel-space geometry contract.
    try:
        roi = AnalysisRoi.from_dict(roi_block)
    except Exception as exc:
        raise ValueError(f"roi cannot be reconstructed: {exc}") from exc
    # Persisted normalized coordinates must agree with the pixel geometry.
    checks = (
        ("left_norm", roi.left_norm, roi.left, roi.image_width),
        ("top_norm", roi.top_norm, roi.top, roi.image_height),
        ("right_norm", roi.right_norm, roi.right, roi.image_width),
        ("bottom_norm", roi.bottom_norm, roi.bottom, roi.image_height),
    )
    for name, expected_norm, pixel, dim in checks:
        expected = pixel / dim
        if abs(float(roi_block[name]) - expected) > 1e-9:
            raise ValueError(
                f"roi.{name} is inconsistent with the pixel geometry "
                f"({roi_block[name]} != {expected})"
            )
    canonical_roi = roi.to_dict()
    return {
        "focal_length_mm": focal,
        "white_balance_kelvin": wb,
        "roi": canonical_roi,
    }


def prepare_setup_workspace(workspace: Path) -> Path:
    """Create or validate an empty setup workspace.
    
    The workspace itself must be a real directory rather than a symlink. Existing
    non-empty directories are rejected so setup artifacts from another run cannot
    be overwritten or mixed silently.
    """
    if not isinstance(workspace, Path):
        raise TypeError("workspace must be a Path")
    if workspace.is_symlink():
        raise RuntimeError(f"refusing a symlinked workspace: {workspace}")
    if not workspace.exists():
        # Setup creation is limited to an existing parent directory.
        try:
            workspace.mkdir()
        except FileNotFoundError as exc:
            raise RuntimeError(f"workspace parent missing: {workspace.parent}") from exc
        except OSError as exc:
            raise RuntimeError(f"failed to create workspace {workspace}: {exc}") from exc
        return workspace
    # Existing workspaces are accepted only when still empty and reusable.
    if not workspace.is_dir():
        raise RuntimeError(f"workspace is not a directory: {workspace}")
    if workspace.is_symlink():
        raise RuntimeError(f"refusing a symlinked workspace: {workspace}")
    try:
        contents = list(workspace.iterdir())
    except OSError as exc:
        raise RuntimeError(f"failed to scan workspace {workspace}: {exc}") from exc
    if contents:
        raise RuntimeError(f"refusing non-empty workspace: {workspace}")
    return workspace


def build_setup_payload(
    *,
    focal_length_mm: float,
    white_balance_kelvin: int,
    roi: AnalysisRoi,
) -> dict:
    """Build the canonical setup payload from validated acquisition context."""
    focal = _validate_focal(focal_length_mm)
    wb = _validate_wb(white_balance_kelvin)
    _validate_roi_instance(roi)
    return {
        "focal_length_mm": focal,
        "white_balance_kelvin": wb,
        "roi": roi.to_dict(),
    }


def write_setup_json(workspace: Path, payload: dict) -> Path:
    """Atomically publish the canonical ``setup.json`` artifact.
    
    Existing setup metadata is never overwritten. The payload is validated before
    writing, and temporary files are removed on failure.
    """
    if not isinstance(workspace, Path):
        raise TypeError("workspace must be a Path")
    if workspace.is_symlink():
        raise RuntimeError(f"refusing a symlinked workspace: {workspace}")
    if not workspace.is_dir():
        raise RuntimeError(f"workspace missing or not a directory: {workspace}")
    setup_path = workspace / SETUP_FILENAME
    if setup_path.is_symlink():
        raise RuntimeError(f"refusing a symlinked setup.json: {setup_path}")
    if setup_path.exists():
        raise RuntimeError(f"refusing to overwrite existing setup.json: {setup_path}")
    canonical = _canonical_payload_from_dict(payload)
    tmp = setup_path.with_name(setup_path.name + ".tmp")
    # Temporary publication must not follow an existing symlink.
    if tmp.is_symlink():
        raise RuntimeError(f"refusing a symlinked temp file: {tmp}")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            json.dump(canonical, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
        os.replace(tmp, setup_path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return setup_path


def read_setup_json(workspace: Path) -> dict:
    """Read ``setup.json`` and validate it against the canonical setup schema."""
    if not isinstance(workspace, Path):
        raise TypeError("workspace must be a Path")
    if workspace.is_symlink():
        raise RuntimeError(f"refusing a symlinked workspace: {workspace}")
    if not workspace.is_dir():
        raise RuntimeError(f"workspace missing or not a directory: {workspace}")
    setup_path = workspace / SETUP_FILENAME
    if setup_path.is_symlink():
        raise RuntimeError(f"refusing a symlinked setup.json: {setup_path}")
    if not setup_path.is_file():
        raise RuntimeError(f"setup.json missing: {setup_path}")
    try:
        text = setup_path.read_text(encoding="utf-8")
        payload = json.loads(text)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"failed to read setup.json: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("setup.json must contain a JSON object")
    return _canonical_payload_from_dict(payload)


def ensure_raw_jpeg_quality(camera: LumixCamera) -> PictureQualitySetting:
    """Ensure and verify that the camera produces both RAW and JPEG.
    
    If the camera already reports a suitable mode, no write is performed. Otherwise
    ``raw_fine`` is set once and verified through a fresh camera readback.
    """
    current = camera.get_picture_quality()
    if getattr(current, "includes_raw", False) and getattr(current, "includes_jpeg", False):
        return current
    camera.set_picture_quality("raw_fine")
    verified = camera.get_picture_quality()
    if (
        getattr(verified, "raw_value", None) != "raw_fine"
        or not getattr(verified, "includes_raw", False)
        or not getattr(verified, "includes_jpeg", False)
    ):
        raise RuntimeError(f"RAW+JPEG verification failed: {verified!r}")
    return verified


def set_and_verify_white_balance_temperature(camera: LumixCamera, kelvin: int) -> int:
    """Set Kelvin white balance and verify both mode and temperature readbacks.
    
    Verification checks both the active white-balance mode and the camera menu value
    used for the requested Kelvin temperature.
    """
    _validate_wb(kelvin)
    camera.set_white_balance_temperature(kelvin)
    mode = camera.get_setting("whitebalance")
    if getattr(mode, "raw_value", None) != "color_temp":
        raise RuntimeError(f"WB mode readback inconsistent: {getattr(mode, 'raw_value', None)!r}")
    menu = camera.get_current_menu()
    item = menu.find("menu_item_id_whitebalance_color_temp")
    if item is None:
        raise RuntimeError("WB menu item menu_item_id_whitebalance_color_temp missing")
    raw_kelvin = item.attributes.get("option2")
    if raw_kelvin is None:
        raise RuntimeError("WB menu option2 missing")
    try:
        parsed = int(str(raw_kelvin).strip())
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"WB menu option2 malformed: {raw_kelvin!r}") from exc
    if parsed != kelvin:
        raise RuntimeError(f"WB temperature readback {parsed!r} != requested {kelvin!r}")
    return kelvin


def center_and_autofocus_once(camera: LumixCamera) -> FocusPosition:
    """Center the focus point and perform the single autofocus action allowed in setup.
    
    The physical focus selector must already be on MF. After this one-shot autofocus
    the lens position becomes part of the fixed setup context and later workflow
    stages must not refocus automatically.
    """
    position = camera.set_focus_position(FOCUS_CENTER_X, FOCUS_CENTER_Y)
    cx = getattr(position, "confirmed_x", None)
    cy = getattr(position, "confirmed_y", None)
    if cx is None or cy is None:
        raise RuntimeError(f"center focus confirmation missing: confirmed_x={cx!r} confirmed_y={cy!r}")
    if isinstance(cx, bool) or not isinstance(cx, int):
        raise RuntimeError(f"center focus confirmation must be int: confirmed_x={cx!r}")
    if isinstance(cy, bool) or not isinstance(cy, int):
        raise RuntimeError(f"center focus confirmation must be int: confirmed_y={cy!r}")
    if abs(cx - FOCUS_CENTER_X) > FOCUS_CONFIRMATION_TOLERANCE or abs(cy - FOCUS_CENTER_Y) > FOCUS_CONFIRMATION_TOLERANCE:
        raise RuntimeError(
            f"center focus confirmation outside tolerance: confirmed=({cx!r},{cy!r}) expected=(500,500)±{FOCUS_CONFIRMATION_TOLERANCE}"
        )
    camera.trigger_one_shot_autofocus()
    return position


def acquire_setup_jpeg(
    camera: LumixCamera,
    workspace: Path,
    *,
    white_balance_kelvin: int,
    download_attempts: int = 3,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
) -> FocalLengthMeasurement:
    """Acquire the retained setup JPEG after final camera preparation.
    
    The function verifies RAW+JPEG quality, sets and verifies Kelvin white balance,
    centers the focus point, performs one-shot autofocus, and acquires the JPEG used
    to document final framing and focal length. Failures clean up only artifacts
    created by the current attempt.
    """
    # Validate setup inputs before any camera side effect.
    _validate_wb(white_balance_kelvin)
    prepare_setup_workspace(workspace)
    setup_jpeg = workspace / SETUP_JPEG_FILENAME
    try:
        ensure_raw_jpeg_quality(camera)
        set_and_verify_white_balance_temperature(camera, white_balance_kelvin)
        center_and_autofocus_once(camera)
        measurement = measure_focal_length(
            camera,
            destination=setup_jpeg,
            download_attempts=download_attempts,
            poll_interval=poll_interval,
            discovery_timeout=discovery_timeout,
        )
        if getattr(measurement, "local_path", None) != setup_jpeg:
            raise RuntimeError(f"retained path mismatch: {getattr(measurement, 'local_path', None)!r} != {setup_jpeg!r}")
        if not setup_jpeg.is_file() or setup_jpeg.is_symlink():
            raise RuntimeError(f"retained setup.jpg missing or symlink: {setup_jpeg}")
        # Reassert the required final quality mode after focal-length acquisition cleanup.
        ensure_raw_jpeg_quality(camera)
        return measurement
    except BaseException:
        # Remove only the retained JPEG created by this failed setup attempt.
        try:
            target = workspace / SETUP_JPEG_FILENAME
            if target.is_symlink() or target.exists():
                target.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _confirm_yes_no(question, *, input_fn=input, output_fn=print) -> bool:
    """Return the operator's explicit yes/no choice, defaulting to no."""
    while True:
        answer = input_fn(question).strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("", "n", "no"):
            return False
        output_fn("Please answer y or n.")


def run_setup(
    camera: LumixCamera,
    workspace: Path,
    *,
    white_balance_kelvin: int,
    input_fn=input,
    output_fn=print,
) -> dict:
    """Run the operator-guided setup workflow.
    
    The operator confirms readiness, the retained setup JPEG is acquired, and the
    ROI is entered and explicitly confirmed against that image. Finalization then
    creates the annotated ROI preview and canonical setup JSON.
    
    This workflow freezes setup context only; it does not create an experiment.
    """
    # Operator readiness is confirmed before any camera configuration changes.
    output_fn("Setup checklist:")
    output_fn("- illumination ON")
    output_fn("- X-Rite/target positioned")
    output_fn("- physical focus selector on MF")
    output_fn("- zoom/framing adjusted manually")
    output_fn("- do not move zoom/focus after confirmation")
    try:
        confirmed = _confirm_yes_no(
            "Is the setup ready to start? [y/N]: ",
            input_fn=input_fn,
            output_fn=output_fn,
        )
    except EOFError as exc:
        raise RuntimeError("setup aborted by operator") from exc
    if not confirmed:
        raise RuntimeError("setup aborted by operator")

    measurement = acquire_setup_jpeg(
        camera,
        workspace,
        white_balance_kelvin=white_balance_kelvin,
    )

    output_fn(f"setup.jpg: {workspace / SETUP_JPEG_FILENAME}")
    output_fn(f"focal_length_mm: {measurement.focal_length_mm}")
    output_fn(f"item_id: {measurement.item_id}")

    # ROI coordinates are entered against the actual retained setup image dimensions.
    try:
        from PIL import Image  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Pillow required for setup.jpg inspection") from exc
    setup_jpg = workspace / SETUP_JPEG_FILENAME
    try:
        with Image.open(setup_jpg) as im:
            width, height = im.size
    except Exception as exc:
        raise RuntimeError(f"failed to read setup.jpg dimensions: {exc}") from exc
    output_fn(f"image width: {width}")
    output_fn(f"image height: {height}")
    output_fn("Inspect setup.jpg before entering ROI.")

    # The operator explicitly confirms the ROI before setup is finalized.
    roi = None
    while True:
        try:
            line = input_fn("Enter ROI left top right bottom: ")
        except EOFError as exc:
            raise RuntimeError("setup aborted by operator") from exc
        parts = line.strip().split()
        if len(parts) != 4:
            output_fn("error: exactly four integers required")
            continue
        try:
            left, top, right, bottom = map(int, parts)
        except ValueError:
            output_fn("error: each value must parse as integer")
            continue
        try:
            candidate = AnalysisRoi(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                image_width=width,
                image_height=height,
            )
        except Exception as exc:
            output_fn(f"error: invalid ROI: {exc}")
            continue
        output_fn(f"ROI: left={candidate.left} top={candidate.top} right={candidate.right} bottom={candidate.bottom}")
        try:
            confirm = input_fn("Use this ROI? [y/N]: ").strip().lower()
        except EOFError as exc:
            raise RuntimeError("setup aborted by operator") from exc
        if confirm in ("y", "yes"):
            roi = candidate
            break
        output_fn("Re-enter ROI")
        continue

    assert roi is not None
    payload = finalize_setup_workspace(
        workspace,
        focal_length_mm=measurement.focal_length_mm,
        white_balance_kelvin=white_balance_kelvin,
        roi=roi,
    )
    output_fn("SETUP COMPLETE")
    output_fn(f"setup.jpg: {workspace / SETUP_JPEG_FILENAME}")
    output_fn(f"setup_roi.jpg: {workspace / SETUP_ROI_JPEG_FILENAME}")
    output_fn(f"setup.json: {workspace / SETUP_FILENAME}")
    return payload


def main(argv: list[str] | None = None) -> int:
    """Parse command-line options and run the interactive setup workflow."""
    import argparse

    parser = argparse.ArgumentParser(description="Operator setup for lumix experiment")
    parser.add_argument("workspace", type=Path, help="setup workspace directory")
    parser.add_argument("--host", default="192.168.54.1", help="camera host")
    parser.add_argument(
        "--white-balance-kelvin",
        type=int,
        default=5000,
        dest="white_balance_kelvin",
        help="Kelvin white balance",
    )
    args = parser.parse_args(argv)
    # Keep camera construction local to CLI execution.
    from lumix_g7 import LumixCamera

    with LumixCamera(args.host) as camera:
        run_setup(camera, Path(args.workspace), white_balance_kelvin=args.white_balance_kelvin)
    return 0


def finalize_setup_workspace(
    workspace: Path,
    *,
    focal_length_mm: float,
    white_balance_kelvin: int,
    roi: AnalysisRoi,
) -> dict:
    """Finalize a prepared workspace from an existing ``setup.jpg``.
    
    The payload and ROI geometry are validated before publication. The annotated
    preview is created first and ``setup.json`` is published last, so a completed
    setup is represented only when all required artifacts are present.
    """
    # Validate the definitive setup metadata before creating output artifacts.
    payload = build_setup_payload(
        focal_length_mm=focal_length_mm,
        white_balance_kelvin=white_balance_kelvin,
        roi=roi,
    )

    # Existing setup artifacts are never overwritten during finalization.
    if not isinstance(workspace, Path):
        raise TypeError("workspace must be a Path")
    if workspace.is_symlink():
        raise RuntimeError(f"refusing a symlinked workspace: {workspace}")
    if not workspace.is_dir():
        raise RuntimeError(f"workspace missing or not a directory: {workspace}")
    setup_jpg = workspace / SETUP_JPEG_FILENAME
    setup_json = workspace / SETUP_FILENAME
    setup_roi_jpg = workspace / SETUP_ROI_JPEG_FILENAME

    if setup_jpg.is_symlink():
        raise RuntimeError(f"refusing a symlinked setup.jpg: {setup_jpg}")
    if not setup_jpg.is_file():
        raise RuntimeError(f"setup.jpg missing or not a regular file: {setup_jpg}")
    if setup_json.is_symlink():
        raise RuntimeError(f"refusing a symlinked setup.json: {setup_json}")
    if setup_json.exists():
        raise RuntimeError(f"setup.json already exists: {setup_json}")
    if setup_roi_jpg.is_symlink():
        raise RuntimeError(f"refusing a symlinked setup_roi.jpg: {setup_roi_jpg}")
    if setup_roi_jpg.exists():
        raise RuntimeError(f"refusing to overwrite existing setup_roi.jpg: {setup_roi_jpg}")

    # ROI geometry must describe the retained setup JPEG exactly.
    try:
        from PIL import Image  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError("Pillow required for JPEG dimension check") from exc
    try:
        with Image.open(setup_jpg) as im:
            w, h = im.size
    except Exception as exc:
        raise RuntimeError(f"failed to read setup.jpg dimensions: {exc}") from exc
    if (roi.image_width, roi.image_height) != (w, h):
        raise ValueError(
            f"ROI image size {roi.image_width}x{roi.image_height} does not match "
            f"JPEG size {w}x{h}"
        )

    # Create the visual ROI artifact before publishing canonical setup metadata.
    created_roi = False
    try:
        draw_roi_on_jpeg(setup_jpg, roi, setup_roi_jpg)
        created_roi = True
    except BaseException:
        # Failed annotation must not leave a partial preview behind.
        if created_roi or setup_roi_jpg.exists():
            try:
                setup_roi_jpg.unlink(missing_ok=True)
            except OSError:
                pass
            created_roi = False
        raise

    # Publish canonical setup metadata only after the preview is complete.
    try:
        write_setup_json(workspace, payload)
    except BaseException as exc:
        # Roll back only the preview created by this finalization attempt.
        if created_roi:
            try:
                setup_roi_jpg.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return payload


if __name__ == "__main__":
    raise SystemExit(main())
