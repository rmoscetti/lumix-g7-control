"""
Lumix G7 Vision — Camera setting value conversions

Centralizes protocol-specific representations used for Lumix camera settings.
In particular, Panasonic encodes shutter speeds as signed fractions with a
fixed denominator of 256, while users normally work with familiar values such
as ``1/125 s`` or ``2 s``. Keeping these conversions in one module prevents
protocol details from leaking into the rest of the package.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

# Panasonic represents shutter speeds with protocol values such as
# ``1792/256`` rather than the familiar photographic notation. This mapping is
# the authoritative translation from the camera representation to the value
# shown to users.
SHUTTER_DISPLAY_BY_RAW = {
    "3584/256": "16000",
    "3499/256": "13000",
    "3414/256": "10000",
    "3328/256": "8000",
    "3243/256": "6400",
    "3158/256": "5000",
    "3072/256": "4000",
    "2987/256": "3200",
    "2902/256": "2500",
    "2816/256": "2000",
    "2731/256": "1600",
    "2646/256": "1300",
    "2560/256": "1000",
    "2475/256": "800",
    "2390/256": "640",
    "2304/256": "500",
    "2219/256": "400",
    "2134/256": "320",
    "2048/256": "250",
    "1963/256": "200",
    "1878/256": "160",
    "1792/256": "125",
    "1707/256": "100",
    "1622/256": "80",
    "1536/256": "60",
    "1451/256": "50",
    "1366/256": "40",
    "1280/256": "30",
    "1195/256": "25",
    "1110/256": "20",
    "1024/256": "15",
    "939/256": "13",
    "854/256": "10",
    "768/256": "8",
    "683/256": "6",
    "598/256": "5",
    "512/256": "4",
    "427/256": "3.2",
    "342/256": "2.5",
    "256/256": "2",
    "171/256": "1.6",
    "86/256": "1.3",
    "0/256": "1",
    "-85/256": "1.3s",
    "-170/256": "1.6s",
    "-256/256": "2s",
    "-341/256": "2.5s",
    "-426/256": "3.2s",
    "-512/256": "4s",
    "-682/256": "5s",
    "-768/256": "6s",
    "-853/256": "8s",
    "-938/256": "10s",
    "-1024/256": "13s",
    "-1109/256": "15s",
    "-1194/256": "20s",
    "-1280/256": "25s",
    "-1365/256": "30s",
    "-1450/256": "40s",
    "-1536/256": "50s",
    "16384/256": "B",
}

# The reverse mapping is derived from the table above so both directions stay
# synchronized automatically.
SHUTTER_RAW_BY_DISPLAY = {
    display: raw for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
}

# Long exposures are written using signed values, but the G7 may return the
# same 16-bit pattern as an unsigned integer. This private lookup converts those
# readbacks back to the signed representation used by the public table.
_SHUTTER_UNSIGNED_BY_SIGNED = {
    str(int(numerator) + 65536) + "/256": raw
    for raw in SHUTTER_DISPLAY_BY_RAW
    if raw.startswith("-") and (numerator := int(raw.partition("/")[0]))
}


def normalize_shutter_raw(raw: str | None) -> str | None:
    """Normalize a shutter value read back from the camera.

    Long exposures written through the CGI interface use signed values such as
    ``-256/256``. The G7 can return the same 16-bit value as ``65280/256``.
    Both strings represent the same underlying bits, so this function converts
    the unsigned form back to the canonical signed form used by this package.
    """
    if raw is None or raw in SHUTTER_DISPLAY_BY_RAW:
        return raw
    return _SHUTTER_UNSIGNED_BY_SIGNED.get(raw)


def parse_fraction_256(value: str | None) -> int | None:
    """Extract the numerator from a Panasonic ``numerator/256`` value.

    ``None`` is returned when the input does not follow the expected protocol
    representation, allowing callers to distinguish invalid values without
    raising an exception.
    """
    if value is None:
        return None
    numerator, separator, denominator = value.partition("/")
    if separator != "/" or denominator != "256":
        return None
    try:
        return int(numerator)
    except ValueError:
        return None


def shutter_seconds(display: str | None) -> float | None:
    """Convert a displayed shutter value to exposure time in seconds.

    Reciprocal values such as ``"125"`` represent 1/125 s, while values ending
    in ``"s"`` represent whole or fractional seconds directly. Bulb mode
    (``"B"``) has no fixed exposure duration and therefore returns ``None``.
    """
    if display is None or display == "B":
        return None
    if display.endswith("s"):
        try:
            return float(display[:-1])
        except ValueError:
            return None
    try:
        return 1.0 / float(display)
    except (ValueError, ZeroDivisionError):
        return None
