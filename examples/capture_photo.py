"""Complete single-photo workflow for a Panasonic Lumix DMC-G7.

Flow: connect -> read/set acquisition settings -> focus -> baseline -> capture
once -> discover/download -> restore settings -> close.

Safety rules:
- never retry an uncertain capture;
- change only settings that can be restored exactly;
- discover by item_id, never by filename or listing order;
- use resource.uri exactly as returned by ContentDirectory;
- keep listing, discovery and download inside media_mode().

The AF area is moved to the center and is not restored because the current API
has no position getter. Tested setup: exposure dial M, focus selector MF.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lumix_g7 import (
    APERTURE_BY_KEY,
    ISO_SENSITIVITIES,
    PICTURE_QUALITY_VALUES,
    SHUTTER_DISPLAY_BY_RAW,
    SHUTTER_SPEED_UNSUPPORTED,
    WHITE_BALANCE_PRESETS,
    WHITE_BALANCE_TEMPERATURE_MAX,
    WHITE_BALANCE_TEMPERATURE_MIN,
    WHITE_BALANCE_TEMPERATURE_STEP,
    LumixCamera,
    LumixCaptureUncertainError,
)

# Invert the public raw -> display table; display values are unique.
_SHUTTER_RAW_BY_DISPLAY = {
    display: raw for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
}

CAMERA_HOST = "192.168.54.1"
CAPTURES_DIR = Path(__file__).resolve().parent / "captures"


def read_kelvin(camera: LumixCamera) -> int | None:
    """Read the current color temperature from the menu."""
    item = camera.get_current_menu().find(
        "menu_item_id_whitebalance_color_temp"
    )
    if item is None:
        return None
    try:
        return int(item.attributes.get("option2", ""))
    except (TypeError, ValueError):
        return None


def snapshot_settings(camera: LumixCamera) -> dict[str, Any]:
    """Save acquisition settings before changing them.

    For color_temp, save Kelvin now. The snapshot also records which settings can
    be restored exactly; the same flags control both modification and restore.
    """
    iso = camera.get_iso()
    shutter = camera.get_shutter_speed()
    aperture = camera.get_aperture()
    quality = camera.get_picture_quality()
    wb = camera.get_setting("whitebalance")
    wb_kelvin = read_kelvin(camera) if wb.raw_value == "color_temp" else None
    return {
        "iso": iso,
        "shutter": shutter,
        "aperture": aperture,
        "quality": quality,
        "wb": wb,
        "wb_kelvin": wb_kelvin,
        "iso_restorable": iso_is_restorable(iso),
        "shutter_restorable": shutter_is_restorable(shutter),
        "aperture_restorable": aperture_is_restorable(aperture),
        "quality_restorable": quality_is_restorable(quality),
        "wb_restorable": wb_is_restorable(wb.raw_value, wb_kelvin),
    }


def iso_is_restorable(iso: Any) -> bool:
    """Return True only if set_iso() can restore this value exactly."""
    return iso.raw_value == "auto" or iso.iso in ISO_SENSITIVITIES


def shutter_is_restorable(shutter: Any) -> bool:
    """Return True only if set_shutter_speed() can restore this value."""
    if shutter.bulb or not shutter.display_value:
        return False
    raw = _SHUTTER_RAW_BY_DISPLAY.get(
        shutter.display_value, shutter.display_value
    )
    return raw in SHUTTER_DISPLAY_BY_RAW and raw not in SHUTTER_SPEED_UNSUPPORTED


def aperture_is_restorable(aperture: Any) -> bool:
    """Return True only for a known Panasonic aperture key with /256."""
    raw = aperture.raw_value
    if not raw:
        return False
    parts = raw.partition("/")
    if parts[1] == "/":
        if parts[2] != "256":
            return False
        try:
            key = int(parts[0])
        except ValueError:
            return False
    else:
        try:
            key = int(raw)
        except ValueError:
            return False
    return key in APERTURE_BY_KEY


def quality_is_restorable(quality: Any) -> bool:
    """Return True only if set_picture_quality() accepts this value."""
    return quality.raw_value in PICTURE_QUALITY_VALUES


def wb_is_restorable(wb_raw: str, wb_kelvin: int | None) -> bool:
    """Return True only for a supported preset or a valid saved Kelvin value."""
    if wb_raw in WHITE_BALANCE_PRESETS:
        return True
    if wb_raw != "color_temp" or wb_kelvin is None:
        return False
    return (
        WHITE_BALANCE_TEMPERATURE_MIN
        <= wb_kelvin
        <= WHITE_BALANCE_TEMPERATURE_MAX
        and wb_kelvin % WHITE_BALANCE_TEMPERATURE_STEP == 0
    )


def restore_settings(camera: LumixCamera, snap: dict[str, Any]) -> None:
    """Restore settings that were safe to change.

    Each restore is independent; one failure does not stop the remaining restores.
    """
    # ISO
    if snap["iso_restorable"]:
        try:
            if snap["iso"].raw_value == "auto":
                camera.set_iso("auto")
            else:
                camera.set_iso(snap["iso"].iso)
        except Exception as exc:  # noqa: BLE001 - best-effort restore
            print(f"  iso restore failed: {exc}")
    else:
        print(
            f"  iso restore skipped: original {snap['iso'].raw_value!r} "
            "not restorable (never modified)"
        )

    # Shutter
    if snap["shutter_restorable"]:
        try:
            camera.set_shutter_speed(snap["shutter"].display_value)
        except Exception as exc:  # noqa: BLE001
            print(f"  shutter restore failed: {exc}")
    else:
        print(
            f"  shutter restore skipped: original {snap['shutter'].raw_value!r} "
            "not restorable (never modified)"
        )

    # Aperture
    if snap["aperture_restorable"]:
        try:
            camera.set_aperture(snap["aperture"].raw_value)
        except Exception as exc:  # noqa: BLE001
            print(f"  aperture restore failed: {exc}")
    else:
        print(
            f"  aperture restore skipped: original {snap['aperture'].raw_value!r} "
            "not restorable (never modified)"
        )

    # Picture quality
    if snap["quality_restorable"]:
        try:
            camera.set_picture_quality(snap["quality"].raw_value)
        except Exception as exc:  # noqa: BLE001
            print(f"  picture quality restore failed: {exc}")
    else:
        print(
            f"  picture quality restore skipped: original "
            f"{snap['quality'].raw_value!r} not restorable (never modified)"
        )

    # White balance; Kelvin comes from the pre-change snapshot.
    if snap["wb_restorable"]:
        try:
            if snap["wb"].raw_value in WHITE_BALANCE_PRESETS:
                camera.set_white_balance(snap["wb"].raw_value)
            else:
                camera.set_white_balance_temperature(snap["wb_kelvin"])
        except Exception as exc:  # noqa: BLE001
            print(f"  WB restore failed: {exc}")
    else:
        print(
            f"  WB restore skipped: original {snap['wb'].raw_value!r} "
            "not restorable (never modified)"
        )


def apply_acquisition_settings(
    camera: LumixCamera, lens: Any, snapshot: dict[str, Any]
) -> None:
    """Apply demo settings only where an exact restore is possible."""
    if snapshot["iso_restorable"]:
        camera.set_iso(800)
    else:
        print(
            "ISO demo skipped: original ISO "
            f"{snapshot['iso'].raw_value!r} cannot be restored safely"
        )

    if snapshot["shutter_restorable"]:
        camera.set_shutter_speed("60")  # 1/60 s
    else:
        print(
            "shutter demo skipped: original "
            f"{snapshot['shutter'].raw_value!r} cannot be restored safely"
        )

    if snapshot["aperture_restorable"]:
        if lens.open_aperture and lens.closed_aperture:
            if lens.open_aperture <= 5.0 <= lens.closed_aperture:
                camera.set_aperture("5.0")
            else:
                print("f/5 not in the current lens range; aperture left unchanged")
    else:
        print(
            "aperture demo skipped: original "
            f"{snapshot['aperture'].raw_value!r} cannot be restored safely"
        )

    if snapshot["quality_restorable"]:
        camera.set_picture_quality("fine")
    else:
        print(
            "picture quality demo skipped: original "
            f"{snapshot['quality'].raw_value!r} cannot be restored safely"
        )

    if snapshot["wb_restorable"]:
        # Exercise Kelvin, then return to daylight for the shot.
        camera.set_white_balance_temperature(5500)
        print("WB set to 5500 K; returning to daylight preset")
        camera.set_white_balance("daylight")
    else:
        print(
            "WB demo skipped: original WB "
            f"{snapshot['wb'].raw_value!r} cannot be restored safely"
        )


def destination_for(item: Any, resource: Any, out_dir: Path) -> Path:
    """Build a local filename from the resource URI path."""
    uri_name = Path(urlsplit(resource.uri).path).name
    if uri_name:
        return out_dir / uri_name
    # No basename: fall back to item_id plus a MIME-derived extension.
    mime = resource.protocol_info.split(":", 3)
    ext = "bin"
    if len(mime) >= 3:
        media = mime[2].split("/", 1)
        if len(media) == 2 and media[0] in ("image", "video", "audio"):
            ext = media[1]
    base = item.item_id or "item"
    return out_dir / f"{base}.{ext}"


def main() -> None:
    with LumixCamera(CAMERA_HOST) as camera:
        print(f"connection_state={camera.connection_state.value}")
        print(f"access_info={camera.access_info}")
        state = camera.get_state()
        print(
            f"cammode={state.camera_mode} battery={state.battery} "
            f"remaining={state.remaining_pictures}"
        )

        capabilities = camera.get_capabilities()
        print(f"model={capabilities.model_name} proto={capabilities.protocol_version}")
        camera.get_all_menu()
        camera.get_current_menu()
        lens = camera.get_lens_info()
        print(
            f"lens range: f/{lens.open_aperture} .. f/{lens.closed_aperture}"
        )

        snapshot = snapshot_settings(camera)
        print("current settings:", {
            "iso": snapshot["iso"].raw_value,
            "shutter": snapshot["shutter"].display_value,
            "aperture": snapshot["aperture"].raw_value,
            "quality": snapshot["quality"].raw_value,
            "wb": snapshot["wb"].raw_value,
        })

        try:
            # Acquisition settings; all restorable.
            apply_acquisition_settings(camera, lens, snapshot)

            # Focus at frame center.
            focus = camera.set_focus_position(500, 500)
            print(f"focus point confirmed: {focus.confirmed_x},{focus.confirmed_y}")
            camera.trigger_one_shot_autofocus()

            # Baseline in playmode; capture after recmode restore.
            with camera.media_mode():
                baseline = camera.get_media_list()
                print(f"baseline items: {len(baseline)}")

            # Exactly one capture. Uncertain means stop, never retry.
            try:
                capture_result = camera.capture()
            except LumixCaptureUncertainError as exc:
                print(f"capture outcome uncertain: {exc}")
                print("stopping: capture() is not retried automatically.")
                return  # finally restores the settings below

            print(
                f"capture: {capture_result.result} "
                f"(took {capture_result.duration_seconds:.3f}s)"
            )

            # Discover and download while playmode is active.
            CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
            with camera.media_mode():
                new_items = camera.discover_new_media(baseline)
                print(f"new items: {len(new_items)}")
                for item in new_items:
                    resource = item.select_original()
                    if resource is None:
                        print(
                            f"  item {item.item_id!r}: no listed resource to download"
                        )
                        continue
                    destination = destination_for(item, resource, CAPTURES_DIR)
                    result = camera.download_media(resource.uri, destination)
                    print(
                        f"  item_id={item.item_id}"
                        f"  title={item.title!r}"
                        f"  protocol={resource.protocol_info}"
                        f"  uri={resource.uri}"
                        f"  destination={destination}"
                        f"  bytes={result.bytes_transferred}"
                    )
        finally:
            print("restoring original settings...")
            restore_settings(camera, snapshot)


if __name__ == "__main__":
    main()
