"""Single white balance preset verification for the DMC-G7.

Reads the initial white balance, sets the requested preset once,
re-reads it and the current menu, then restores the exact original value
and verifies the restore. No write retries, no capture.
"""

from __future__ import annotations

import argparse
import logging
import time

from lumix_g7 import LumixCamera, LumixError, WHITE_BALANCE_PRESETS

PROBE_LOG = "lumix_wb_probe.log"
LOGGER = logging.getLogger(__name__)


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


def _restore(camera: LumixCamera, restore: str) -> None:
    try:
        result = camera.set_white_balance(restore)
        LOGGER.info("wb_restore value=%s result=%s", restore, result.result)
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
    LOGGER.info("wb_restored value=%s ok=%s", restored, restored == restore)


def probe_wb(value: str, restore: str) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_wb(camera, "initial")
        _read_curmenu(camera)
        if initial is None:
            LOGGER.error("probe_aborted initial_unreadable")
            return
        if value not in WHITE_BALANCE_PRESETS or restore not in WHITE_BALANCE_PRESETS:
            LOGGER.error("probe_aborted unknown_value value=%s restore=%s", value, restore)
            return

        try:
            result = camera.set_white_balance(value)
        except LumixError as exc:
            LOGGER.error(
                "wb_set_failed operation=%s result=%s raw=%r error=%s",
                getattr(exc, "operation", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            _read_wb(camera, "after_failure")
            _restore(camera, restore)
            return
        LOGGER.info("wb_set value=%s result=%s", value, result.result)
        time.sleep(0.5)
        applied = _read_wb(camera, "after_set")
        _read_curmenu(camera)
        if applied != value:
            LOGGER.warning("wb_mismatch requested=%s applied=%s", value, applied)
    finally:
        _restore(camera, restore)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("value", choices=sorted(WHITE_BALANCE_PRESETS))
    parser.add_argument("--restore", choices=sorted(WHITE_BALANCE_PRESETS))
    args = parser.parse_args()
    probe_wb(args.value, args.restore or args.value)


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    main()
