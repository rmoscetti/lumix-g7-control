"""Shutter speed candidate sweep for the DMC-G7.

Writes every raw shutter value declared by the sources (SHUTTER_DISPLAY_BY_RAW,
excluding bulb), exactly once each, re-reads after every write and records
requested vs applied raw. Classifies each candidate as applied exactly,
rounded/clamped by the camera, or rejected. The original raw value is
restored at the end even in case of error. No write retries, no capture.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import LumixCamera, LumixError, ShutterSpeedSetting

PROBE_LOG = "lumix_shutter_sweep_probe.log"
LOGGER = logging.getLogger(__name__)

ORIGINAL_RAW = "2646/256"


def _read_shutter(camera: LumixCamera, stage: str) -> ShutterSpeedSetting | None:
    try:
        setting = camera.get_shutter_speed()
    except LumixError as exc:
        LOGGER.warning(
            "shutter_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    return setting


def _restore(camera: LumixCamera) -> None:
    try:
        restore = camera.set_shutter_speed(ORIGINAL_RAW)
        LOGGER.info("shutter_restore result=%s raw=%r", restore.result, restore.raw_response)
    except LumixError as exc:
        LOGGER.error(
            "shutter_restore_failed operation=%s result=%s raw=%r error=%s",
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return
    restored = _read_shutter(camera, "after_restore")
    if restored is None:
        LOGGER.error("shutter_restore_unverifiable")
        return
    LOGGER.info(
        "shutter_restored raw=%s ok=%s",
        restored.raw_value,
        restored.raw_value == ORIGINAL_RAW,
    )


def probe_shutter_sweep() -> None:
    from lumix_g7 import SHUTTER_DISPLAY_BY_RAW

    candidates = [
        raw for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
        if display != "B"
    ]
    camera = LumixCamera("192.168.54.1", read_retries=0)
    results: list[tuple[str, str, str]] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        LOGGER.info(
            "shutter_sweep_plan candidates=%s original=%s", len(candidates), ORIGINAL_RAW
        )

        for raw in candidates:
            try:
                result = camera.set_shutter_speed(raw)
            except LumixError as exc:
                LOGGER.error(
                    "shutter_value value=%s rejected operation=%s result=%s raw=%r error=%s",
                    raw,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    getattr(exc, "raw_response", None),
                    exc,
                )
                results.append((raw, "rejected", "rejected"))
                time.sleep(0.5)
                continue
            applied = _read_shutter(camera, f"after_set_{raw}")
            if applied is None:
                results.append((raw, "readback_failed", "readback_failed"))
                continue
            if applied.raw_value == raw:
                classification = "exact"
            else:
                classification = "rounded"
            LOGGER.info(
                "shutter_value value=%s write=%s applied=%s classification=%s",
                raw,
                result.result,
                applied.raw_value,
                classification,
            )
            results.append((raw, applied.raw_value, classification))
            time.sleep(0.5)
    finally:
        _restore(camera)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)

    exact = [r for r in results if r[2] == "exact"]
    rounded = [r for r in results if r[2] == "rounded"]
    rejected = [r for r in results if r[2] == "rejected"]
    readback_failed = [r for r in results if r[2] == "readback_failed"]
    LOGGER.info(
        "shutter_sweep_result total=%s exact=%s rounded=%s rejected=%s readback_failed=%s",
        len(results),
        len(exact),
        len(rounded),
        len(rejected),
        len(readback_failed),
    )
    if rounded:
        LOGGER.info("shutter_sweep_rounded %r", [(r[0], r[1]) for r in rounded])
    if rejected:
        LOGGER.info("shutter_sweep_rejected %r", [r[0] for r in rejected])


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_shutter_sweep()
