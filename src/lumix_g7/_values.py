from __future__ import annotations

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

SHUTTER_RAW_BY_DISPLAY = {
    display: raw for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
}

_SHUTTER_UNSIGNED_BY_SIGNED = {
    str(int(numerator) + 65536) + "/256": raw
    for raw in SHUTTER_DISPLAY_BY_RAW
    if raw.startswith("-") and (numerator := int(raw.partition("/")[0]))
}


def normalize_shutter_raw(raw: str | None) -> str | None:
    """Map an unsigned 16-bit shutter readback to its signed form.

    The G7 reports long exposures written via CGI (signed keys such as
    ``-256/256``) back in unsigned 16-bit form (``65280/256``). Both are
    the same bits; this normalizes readbacks to the signed form used by
    the public mapping.
    """
    if raw is None or raw in SHUTTER_DISPLAY_BY_RAW:
        return raw
    return _SHUTTER_UNSIGNED_BY_SIGNED.get(raw)


def parse_fraction_256(value: str | None) -> int | None:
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
