"""Aperture candidate sweep for the DMC-G7.

Writes every aperture key declared by the sources, exactly once each,
re-reads after every write and records requested vs applied. Classifies
each candidate as applied exactly, clamped/transformed, or rejected.
The original value 1195/256 is restored at the end even in case of
error. No write retries, no capture, zoom/focal length untouched.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import APERTURE_BY_KEY, LumixCamera, LumixError

PROBE_LOG = "lumix_aperture_sweep_probe.log"
LOGGER = logging.getLogger(__name__)

ORIGINAL_RAW = "1195/256"


def _read_aperture(camera: LumixCamera, stage: str) -> str | None:
    try:
        setting = camera.get_aperture()
    except LumixError as exc:
        LOGGER.warning(
            "aperture_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info("aperture_read stage=%s raw=%s f=%s", stage, setting.raw_value, setting.f_number)
    return setting.raw_value


def _restore(camera: LumixCamera) -> None:
    try:
        restore = camera.set_aperture(ORIGINAL_RAW)
        LOGGER.info("aperture_restore result=%s raw=%r", restore.result, restore.raw_response)
    except LumixError as exc:
        LOGGER.error(
            "aperture_restore_failed operation=%s result=%s raw=%r error=%s",
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return
    restored = _read_aperture(camera, "after_restore")
    if restored is None:
        LOGGER.error("aperture_restore_unverifiable")
        return
    LOGGER.info(
        "aperture_restored raw=%s ok=%s",
        restored,
        restored == ORIGINAL_RAW,
    )


def probe_aperture_sweep() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    results: list[tuple[int, str, str]] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        try:
            lens = camera.get_lens_info()
            LOGGER.info(
                "lens_range open=%s f/%s closed=%s f/%s zoom_min=%s zoom_max=%s",
                lens.open_aperture_raw,
                lens.open_aperture,
                lens.closed_aperture_raw,
                lens.closed_aperture,
                lens.minimum_zoom,
                lens.maximum_zoom,
            )
            open_key = int(lens.open_aperture_raw.partition("/")[0])
        except (LumixError, AttributeError) as exc:
            LOGGER.error("lens_info_unavailable error=%s", exc)
            open_key = 0
        LOGGER.info("aperture_sweep_plan original=%s open_key=%s", ORIGINAL_RAW, open_key)

        for key in sorted(APERTURE_BY_KEY):
            raw = f"{key}/256"
            expected_display = APERTURE_BY_KEY[key]
            try:
                result = camera.set_aperture(raw)
            except LumixError as exc:
                LOGGER.error(
                    "aperture_value key=%s expected=%s rejected operation=%s result=%s raw=%r error=%s",
                    key,
                    expected_display,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    getattr(exc, "raw_response", None),
                    exc,
                )
                results.append((key, raw, "rejected"))
                time.sleep(0.5)
                continue
            applied = _read_aperture(camera, f"after_set_{key}")
            if applied is None:
                results.append((key, raw, "readback_failed"))
                continue
            if applied == raw:
                classification = "exact"
            else:
                classification = "clamped"
            LOGGER.info(
                "aperture_value key=%s expected=%s write=%s readback=%s classification=%s",
                key,
                expected_display,
                result.result,
                applied,
                classification,
            )
            results.append((key, applied, classification))
            time.sleep(0.5)
    finally:
        _restore(camera)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)

    exact = [r for r in results if r[2] == "exact"]
    clamped = [r for r in results if r[2] == "clamped"]
    rejected = [r for r in results if r[2] == "rejected"]
    LOGGER.info(
        "aperture_sweep_result total=%s exact=%s clamped=%s rejected=%s",
        len(results),
        len(exact),
        len(clamped),
        len(rejected),
    )
    if clamped:
        LOGGER.info("aperture_sweep_clamped %r", [(r[0], APERTURE_BY_KEY[r[0]], r[1]) for r in clamped])
    if rejected:
        LOGGER.info("aperture_sweep_rejected %r", [r[0] for r in rejected])
    outside_range = [r for r in exact + clamped if r[0] < open_key]
    if outside_range:
        LOGGER.warning(
            "aperture_sweep_outside_lens_range keys=%r (below open %s) — DISPLAY VERIFICATION REQUIRED",
            [r[0] for r in outside_range],
            open_key,
        )


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_aperture_sweep()
