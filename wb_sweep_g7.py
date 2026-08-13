"""White balance preset sweep for the DMC-G7.

Writes each simple preset once and records, for every value: the
requested value, the Panasonic response, the value re-read from
getsetting&type=whitebalance and the value shown by curmenu. Restores
the original white balance at the end even in case of error. No write
retries, no capture.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import LumixCamera, LumixError, WHITE_BALANCE_PRESETS

PROBE_LOG = "lumix_wb_sweep_probe.log"
LOGGER = logging.getLogger(__name__)

SWEEP_VALUES = sorted(WHITE_BALANCE_PRESETS)
ORIGINAL = "daylight"


def _read_wb(camera: LumixCamera, stage: str) -> str | None:
    try:
        setting = camera.get_setting("whitebalance")
    except LumixError as exc:
        LOGGER.warning(
            "wb_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info("wb_read stage=%s raw=%s", stage, setting.raw_value)
    return setting.raw_value


def _read_curmenu(camera: LumixCamera) -> str | None:
    try:
        menu = camera.get_current_menu()
    except LumixError as exc:
        LOGGER.warning("curmenu_read error=%s", exc)
        return None
    item = menu.find("menu_item_id_whitebalance")
    if item is None:
        LOGGER.warning("curmenu_whitebalance item not found")
        return None
    value = item.attributes.get("value")
    LOGGER.info(
        "curmenu_whitebalance value=%s enable=%s",
        value,
        item.attributes.get("enable"),
    )
    return value


def _restore(camera: LumixCamera) -> None:
    try:
        result = camera.set_white_balance(ORIGINAL)
        LOGGER.info("wb_restore value=%s result=%s", ORIGINAL, result.result)
    except LumixError as exc:
        LOGGER.error(
            "wb_restore_failed operation=%s result=%s raw=%r error=%s",
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return
    time.sleep(0.5)
    restored = _read_wb(camera, "after_restore")
    _read_curmenu(camera)
    if restored is None:
        LOGGER.error("wb_restore_unverifiable")
        return
    LOGGER.info("wb_restored value=%s ok=%s", restored, restored == ORIGINAL)


def probe_wb_sweep() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    results: list[tuple[str, str, str | None, str | None]] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        initial = _read_wb(camera, "initial")
        _read_curmenu(camera)
        if initial is None:
            LOGGER.error("probe_aborted initial_unreadable")
            return
        if initial != ORIGINAL:
            LOGGER.warning("wb_initial_differs expected=%s got=%s", ORIGINAL, initial)

        for value in SWEEP_VALUES:
            try:
                result = camera.set_white_balance(value)
            except LumixError as exc:
                LOGGER.error(
                    "wb_value value=%s rejected operation=%s result=%s raw=%r error=%s",
                    value,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    getattr(exc, "raw_response", None),
                    exc,
                )
                results.append((value, "rejected", _read_wb(camera, f"after_failure_{value}"), None))
                time.sleep(0.5)
                continue
            time.sleep(0.5)
            applied = _read_wb(camera, f"after_set_{value}")
            curmenu_value = _read_curmenu(camera)
            LOGGER.info(
                "wb_value requested=%s response=%s readback=%s curmenu=%s",
                value,
                result.result,
                applied,
                curmenu_value,
            )
            results.append((value, result.result, applied, curmenu_value))
            if applied != value:
                LOGGER.warning("wb_mismatch requested=%s applied=%s", value, applied)
            time.sleep(0.5)
    finally:
        _restore(camera)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)

    ok = [r for r in results if r[2] == r[0]]
    LOGGER.info(
        "wb_sweep_result total=%s exact=%s mismatched=%s",
        len(results),
        len(ok),
        len(results) - len(ok),
    )
    if len(results) - len(ok):
        LOGGER.warning("wb_sweep_anomalies %r", [r for r in results if r[2] != r[0]])


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_wb_sweep()
