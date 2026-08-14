"""Fixed-settings RAW time series for controlled food acquisitions.

Captures one RAW every two minutes for two hours (60 frames, first at t=0)
to follow color, browning, drying and surface/texture/shape changes.
Exposure and focus are fixed before the series and never changed between
frames; RAW keeps camera data for quantitative processing. Radiometric
calibration, optimal exposure, and dark/white references are out of scope.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lumix_g7 import (
    APERTURE_BY_KEY,
    ISO_SENSITIVITIES,
    PICTURE_QUALITY_VALUES,
    SHUTTER_DISPLAY_BY_RAW,
    SHUTTER_SPEED_UNSUPPORTED,
    LumixCamera,
    LumixCaptureUncertainError,
    LumixDiscoveryTimeoutError,
)

# Reverse lookup used to decide whether the original shutter can be
# restored exactly.
_SHUTTER_RAW_BY_DISPLAY = {
    display: raw for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
}

CAMERA_HOST = "192.168.54.1"
INTERVAL_SECONDS = 120.0
DURATION_SECONDS = 2 * 60 * 60

# Example values only; replace them with settings defined by your
# experimental protocol.
ISO = 200
SHUTTER = "60"    # 1/60 s
APERTURE = "5.0"  # f/5

# Schedule slack: a frame up to this late is normal jitter, beyond is a miss.
MAX_LATE_SECONDS = 1.0

OUT_DIR = Path(__file__).resolve().parent / "captures" / "food_timeseries"


def frame_deadlines(duration_seconds: float, interval_seconds: float) -> list[float]:
    """Return fixed capture offsets from the start of the time series."""
    return [
        index * interval_seconds
        for index in range(int(duration_seconds / interval_seconds))
    ]


def frame_name(index: int, resource: Any) -> str:
    """Local filename, using the extension the camera declared for the resource."""
    suffix = Path(urlsplit(resource.uri).path).suffix or ".bin"
    return f"frame_{index:04d}{suffix}"


def declares_cam_raw(protocol_info: str) -> bool:
    """True when protocol_info declares the exact PANASONIC.COM_PN=CAM_RAW token.

    The match is against a ';'-separated component, so lookalike tokens such
    as CAM_RAW_PREVIEW are not mistaken for RAW.
    """
    return any(
        part.strip() == "PANASONIC.COM_PN=CAM_RAW"
        for part in protocol_info.split(";")
    )


def raw_resources(items: Any) -> list[Any]:
    """The CAM_RAW resources among the new items.

    This workflow needs RAW specifically, so it selects the exact CAM_RAW
    resource instead of the generic select_original() choice. There is no
    JPEG fallback.
    """
    return [
        resource
        for item in items
        for resource in item.resources
        if declares_cam_raw(resource.protocol_info)
    ]


def iso_is_restorable(iso: Any) -> bool:
    """Return whether the original ISO can be restored exactly."""
    return iso.raw_value == "auto" or iso.iso in ISO_SENSITIVITIES


def shutter_is_restorable(shutter: Any) -> bool:
    """Return whether the original shutter can be restored exactly."""
    raw = _SHUTTER_RAW_BY_DISPLAY.get(shutter.display_value, shutter.display_value)
    return not shutter.bulb and raw in SHUTTER_DISPLAY_BY_RAW and raw not in SHUTTER_SPEED_UNSUPPORTED


def aperture_is_restorable(aperture: Any) -> bool:
    """Return whether the original aperture can be restored exactly."""
    key, _, denominator = aperture.raw_value.partition("/")
    return denominator == "256" and key.isdigit() and int(key) in APERTURE_BY_KEY


def quality_is_restorable(quality: Any) -> bool:
    """Return whether the original picture quality can be restored exactly."""
    return quality.raw_value in PICTURE_QUALITY_VALUES


def snapshot_settings(camera: LumixCamera) -> dict[str, Any]:
    """Save the camera settings this example will temporarily change."""
    return {
        "iso": camera.get_iso(),
        "shutter": camera.get_shutter_speed(),
        "aperture": camera.get_aperture(),
        "quality": camera.get_picture_quality(),
    }


def non_restorable_settings(snap: dict[str, Any]) -> list[str]:
    """Names of settings whose original values cannot be restored exactly.

    A non-empty result means the series must stop before changing anything,
    avoiding a partially applied acquisition setup.
    """
    names = []
    if not iso_is_restorable(snap["iso"]):
        names.append("ISO")
    if not shutter_is_restorable(snap["shutter"]):
        names.append("shutter")
    if not aperture_is_restorable(snap["aperture"]):
        names.append("aperture")
    if not quality_is_restorable(snap["quality"]):
        names.append("picture quality")
    return names


def apply_settings(camera: LumixCamera) -> None:
    """Apply the fixed acquisition settings for the time series."""
    camera.set_iso(ISO)
    camera.set_shutter_speed(SHUTTER)
    camera.set_aperture(APERTURE)
    camera.set_picture_quality("raw")


def readback_matches(camera: LumixCamera) -> list[str]:
    """Names of settings whose applied value differs from what was requested.

    The camera can accept a request but apply a different value, so the
    series starts only after verifying what was really applied.
    """
    mismatched = []
    if camera.get_iso().iso != ISO:
        mismatched.append("ISO")
    if camera.get_shutter_speed().display_value != SHUTTER:
        mismatched.append("shutter")
    if camera.get_aperture().f_number != float(APERTURE):
        mismatched.append("aperture")
    if camera.get_picture_quality().raw_value != "raw":
        mismatched.append("picture quality")
    return mismatched


def _restore(camera: LumixCamera, label: str, restorable: bool, do: Any) -> None:
    """Best-effort restore of one setting; a failure is reported, not fatal."""
    if restorable:
        try:
            do()
        except Exception as exc:  # noqa: BLE001 - best-effort restore
            print(f"  {label} restore failed: {exc}")


def restore_settings(camera: LumixCamera, snap: dict[str, Any]) -> None:
    """Restore the original settings even when the series stops early."""
    _restore(camera, "iso", iso_is_restorable(snap["iso"]), lambda: camera.set_iso("auto" if snap["iso"].raw_value == "auto" else snap["iso"].iso))
    _restore(camera, "shutter", shutter_is_restorable(snap["shutter"]), lambda: camera.set_shutter_speed(snap["shutter"].display_value))
    _restore(camera, "aperture", aperture_is_restorable(snap["aperture"]), lambda: camera.set_aperture(snap["aperture"].raw_value))
    _restore(camera, "quality", quality_is_restorable(snap["quality"]), lambda: camera.set_picture_quality(snap["quality"].raw_value))


def wait_for_deadline(deadline: float, now: float) -> float | None:
    """Seconds to sleep for an absolute deadline; None when it is missed.

    Absolute deadlines keep capture and download time from accumulating as
    schedule drift. A frame later than MAX_LATE_SECONDS stops the series
    instead of capturing frames back-to-back to catch up.
    """
    wait = deadline - now
    if wait > 0:
        return wait
    return None if wait < -MAX_LATE_SECONDS else 0.0


def main() -> None:
    frames = frame_deadlines(DURATION_SECONDS, INTERVAL_SECONDS)
    with LumixCamera(CAMERA_HOST) as camera:
        # Save the settings that will be changed temporarily.
        snap = snapshot_settings(camera)

        # Stop before any change when an exact restore is impossible.
        problems = non_restorable_settings(snap)
        if problems:
            print(f"{', '.join(problems)} not restorable; stopping")
            return

        try:
            # Apply the fixed acquisition settings.
            apply_settings(camera)

            # Verify what the camera actually applied before starting the series.
            mismatched = readback_matches(camera)
            if mismatched:
                print(f"readback mismatch: {', '.join(mismatched)}; stopping")
                return

            # Focus once so autofocus cannot introduce frame-to-frame variation.
            camera.set_focus_position(500, 500)
            camera.trigger_one_shot_autofocus()

            OUT_DIR.mkdir(parents=True, exist_ok=True)
            # Record the media baseline so new item IDs can be identified after capture.
            with camera.media_mode():
                baseline = list(camera.get_media_list())

            # Use absolute deadlines so capture and download time do not
            # accumulate as schedule drift.
            start = time.monotonic()
            for index in range(len(frames)):
                frame = f"frame {index + 1:03d}/{len(frames):03d}"
                wait = wait_for_deadline(start + frames[index], time.monotonic())
                if wait is None:
                    print(f"{frame}: acquisition deadline missed; stopping")
                    return
                if wait > 0:
                    time.sleep(wait)

                # Never retry: an uncertain capture may already have produced a photo.
                try:
                    camera.capture()
                except LumixCaptureUncertainError as exc:
                    print(f"{frame}: uncertain capture, stopping: {exc}")
                    return

                with camera.media_mode():
                    try:
                        new_items = camera.discover_new_media(baseline)
                    except LumixDiscoveryTimeoutError as exc:
                        print(f"{frame}: no new item indexed, stopping: {exc}")
                        return

                    # Download only the RAW resource the camera explicitly declared.
                    raws = raw_resources(new_items)
                    if len(raws) != 1:
                        print(f"{frame}: expected one CAM_RAW resource, found {len(raws)}; stopping")
                        return
                    destination = OUT_DIR / frame_name(index, raws[0])
                    camera.download_media(raws[0].uri, destination)
                    print(f"{frame} -> {destination.name}")
                    # Extend the baseline so the next frame discovers only newer items.
                    baseline.extend(new_items)
        finally:
            # Restore the original settings even when the series stops early.
            restore_settings(camera, snap)


if __name__ == "__main__":
    main()