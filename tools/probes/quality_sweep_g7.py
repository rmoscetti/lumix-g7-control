"""Picture quality sweep for the DMC-G7.

Writes each confirmed quality value once and records, for every value:
the requested value, the Panasonic response, the value re-read from
getsetting&type=quality and the value shown by curmenu. Restores the
original quality at the end even in case of error. No write retries,
no capture.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import LumixCamera, LumixError, PICTURE_QUALITY_VALUES

PROBE_LOG = "lumix_quality_sweep_probe.log"
LOGGER = logging.getLogger(__name__)

SWEEP_VALUES = sorted(PICTURE_QUALITY_VALUES)


def _read_quality(camera: LumixCamera, stage: str) -> str | None:
    try:
        setting = camera.get_picture_quality()
    except LumixError as exc:
        LOGGER.warning(
            "quality_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info(
        "quality_read stage=%s raw=%s includes_raw=%s includes_jpeg=%s jpeg_quality=%s",
        stage,
        setting.raw_value,
        setting.includes_raw,
        setting.includes_jpeg,
        setting.jpeg_quality,
    )
    return setting.raw_value


def _read_curmenu(camera: LumixCamera) -> str | None:
    try:
        menu = camera.get_current_menu()
    except LumixError as exc:
        LOGGER.warning("curmenu_read error=%s", exc)
        return None
    item = menu.find("menu_item_id_quality")
    if item is None:
        LOGGER.warning("curmenu_quality item not found")
        return None
    value = item.attributes.get("value")
    LOGGER.info(
        "curmenu_quality value=%s enable=%s",
        value,
        item.attributes.get("enable"),
    )
    return value


def probe_quality_sweep(restore: str) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    results: list[tuple[str, str, str | None, str | None]] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        initial = _read_quality(camera, "initial")
        _read_curmenu(camera)
        if initial is None:
            LOGGER.error("probe_aborted initial_unreadable")
            return

        for value in SWEEP_VALUES:
            try:
                result = camera.set_picture_quality(value)
            except LumixError as exc:
                LOGGER.error(
                    "quality_value value=%s rejected operation=%s result=%s raw=%r error=%s",
                    value,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    getattr(exc, "raw_response", None),
                    exc,
                )
                results.append((value, "rejected", _read_quality(camera, f"after_failure_{value}"), None))
                time.sleep(0.5)
                continue
            time.sleep(0.5)
            applied = _read_quality(camera, f"after_set_{value}")
            curmenu_value = _read_curmenu(camera)
            LOGGER.info(
                "quality_value requested=%s response=%s readback=%s curmenu=%s",
                value,
                result.result,
                applied,
                curmenu_value,
            )
            results.append((value, result.result, applied, curmenu_value))
            if applied != value:
                LOGGER.warning("quality_mismatch requested=%s applied=%s", value, applied)
            time.sleep(0.5)
    finally:
        _restore(camera, restore)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)

    ok = [r for r in results if r[2] == r[0]]
    LOGGER.info(
        "quality_sweep_result total=%s exact=%s mismatched=%s",
        len(results),
        len(ok),
        len(results) - len(ok),
    )
    if len(results) - len(ok):
        LOGGER.warning(
            "quality_sweep_anomalies %r",
            [r for r in results if r[2] != r[0]],
        )


def _restore(camera: LumixCamera, restore: str) -> None:
    try:
        result = camera.set_picture_quality(restore)
        LOGGER.info("quality_restore value=%s result=%s", restore, result.result)
    except LumixError as exc:
        LOGGER.error(
            "quality_restore_failed operation=%s result=%s raw=%r error=%s",
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return
    time.sleep(0.5)
    restored = _read_quality(camera, "after_restore")
    _read_curmenu(camera)
    if restored is None:
        LOGGER.error("quality_restore_unverifiable")
        return
    LOGGER.info(
        "quality_restored value=%s ok=%s",
        restored,
        restored == restore,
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
    probe_quality_sweep("fine")
