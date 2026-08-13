"""Kelvin white balance verification for the DMC-G7.

Reads the initial white balance and current temperature (curmenu
option2), sets color_temp to a single Kelvin value with one setsetting,
re-reads WB/temperature, restores the exact original white balance and
verifies the restore. No write retries, no capture.
"""

from __future__ import annotations

import argparse
import logging
import time
import xml.etree.ElementTree as ET

from lumix_g7 import LumixCamera, LumixError

PROBE_LOG = "lumix_wb_kelvin_probe.log"
LOGGER = logging.getLogger(__name__)

MIN_K = 2500
MAX_K = 10000
STEP_K = 100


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


def _read_curmenu_wb(camera: LumixCamera) -> tuple[str | None, str | None]:
    try:
        menu = camera.get_current_menu()
    except LumixError as exc:
        LOGGER.warning("curmenu_read error=%s", exc)
        return None, None
    item = menu.find("menu_item_id_whitebalance_color_temp")
    if item is not None:
        LOGGER.info(
            "curmenu_color_temp value=%s option=%s option2=%s",
            item.attributes.get("value"),
            item.attributes.get("option"),
            item.attributes.get("option2"),
        )
    value_item = menu.find("menu_item_id_whitebalance")
    if value_item is not None:
        LOGGER.info(
            "curmenu_whitebalance value=%s",
            value_item.attributes.get("value"),
        )
    main = value_item.attributes.get("value") if value_item is not None else None
    temperature = item.attributes.get("option2") if item is not None else None
    return main, temperature


def _set_kelvin(camera: LumixCamera, kelvin: int) -> None:
    response = camera._transport.request(
        "setsetting",
        operation="set_white_balance_temperature",
        params={
            "type": "whitebalance",
            "value": "color_temp",
            "value2": str(kelvin),
        },
    )
    LOGGER.info("kelvin_set k=%s result=%s", kelvin, response.result)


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
    LOGGER.info("wb_restored value=%s ok=%s", restored, restored == restore)


def probe_kelvin(kelvin: int, restore: str) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_wb(camera, "initial")
        _read_curmenu_wb(camera)
        if initial is None:
            LOGGER.error("probe_aborted initial_unreadable")
            return
        if not (MIN_K <= kelvin <= MAX_K) or kelvin % STEP_K:
            LOGGER.error("probe_aborted out_of_range k=%s", kelvin)
            return

        _set_kelvin(camera, kelvin)
        time.sleep(0.5)
        applied = _read_wb(camera, "after_set")
        _read_curmenu_wb(camera)
        if applied not in ("color_temp", None):
            LOGGER.warning("wb_mismatch requested=color_temp applied=%s", applied)
    finally:
        _restore(camera, restore)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kelvin", type=int)
    parser.add_argument("--restore", choices=["auto", "daylight", "cloudy", "shade", "halogen", "flash"])
    args = parser.parse_args()
    probe_kelvin(args.kelvin, args.restore or "daylight")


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
