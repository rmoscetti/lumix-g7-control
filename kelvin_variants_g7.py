"""Kelvin variant experiments for the DMC-G7 (no capture, no retries).

Tests, one write at a time with readback after each, which CGI variant
actually activates color_temp and sets the Kelvin value (curmenu
option2). Restores the original white balance at the end.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import LumixCamera, LumixError

PROBE_LOG = "lumix_kelvin_variants.log"
LOGGER = logging.getLogger(__name__)

VARIANTS = [
    ({"type": "whitebalance", "value": "color_temp"}, "activate only"),
    ({"type": "whitebalance", "value": "color_temp", "value2": "5000"}, "activate + value2"),
    ({"type": "whitebalance", "value": "color_temp", "value3": "5000"}, "value3 variant"),
    ({"type": "whitebalance", "value2": "5000"}, "value2 only"),
    ({"type": "color_temp", "value": "5000"}, "type color_temp"),
]


def _read_state(camera: LumixCamera, stage: str) -> None:
    try:
        setting = camera.get_setting("whitebalance")
        LOGGER.info("wb_read stage=%s raw=%s", stage, setting.raw_value)
    except LumixError as exc:
        LOGGER.warning("wb_read stage=%s error=%s", stage, exc)
    try:
        menu = camera.get_current_menu()
        item = menu.find("menu_item_id_whitebalance_color_temp")
        value_item = menu.find("menu_item_id_whitebalance")
        if item is not None:
            LOGGER.info(
                "curmenu_color_temp stage=%s option2=%s",
                stage,
                item.attributes.get("option2"),
            )
        if value_item is not None:
            LOGGER.info(
                "curmenu_whitebalance stage=%s value=%s",
                stage,
                value_item.attributes.get("value"),
            )
    except LumixError as exc:
        LOGGER.warning("curmenu_read stage=%s error=%s", stage, exc)


def probe_variants() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        _read_state(camera, "initial")

        for params, label in VARIANTS:
            try:
                response = camera._transport.request(
                    "setsetting",
                    operation=f"variant_{label.replace(' ', '_')}",
                    params=params,
                )
                LOGGER.info("variant %s params=%s result=%s", label, params, response.result)
            except LumixError as exc:
                LOGGER.error(
                    "variant %s failed operation=%s result=%s raw=%r error=%s",
                    label,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    getattr(exc, "raw_response", None),
                    exc,
                )
            time.sleep(0.5)
            _read_state(camera, f"after_{label[:20]}")
    finally:
        try:
            result = camera.set_white_balance("daylight")
            LOGGER.info("wb_restore value=daylight result=%s", result.result)
        except LumixError as exc:
            LOGGER.error("wb_restore_failed error=%s", exc)
        time.sleep(0.5)
        _read_state(camera, "after_restore")
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_variants()
