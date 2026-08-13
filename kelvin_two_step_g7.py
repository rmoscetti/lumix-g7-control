"""Two-step Kelvin white balance test for the DMC-G7.

Activates color_temp (first write), then sets the requested Kelvin value
(second write), re-reads WB/temperature, and leaves the value active for
a physical display check. The caller then confirms; restore is done
explicitly. No write retries, no capture.
"""

from __future__ import annotations

import argparse
import logging
import time

from lumix_g7 import LumixCamera, LumixError

PROBE_LOG = "lumix_wb_kelvin2.log"
LOGGER = logging.getLogger(__name__)

MIN_K = 2500
MAX_K = 10000
STEP_K = 100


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


def probe_kelvin(kelvin: int) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        _read_state(camera, "initial")

        response = camera._transport.request(
            "setsetting",
            operation="activate_color_temp",
            params={"type": "whitebalance", "value": "color_temp"},
        )
        LOGGER.info("activate_color_temp result=%s", response.result)
        time.sleep(0.5)
        _read_state(camera, "after_activate")

        response = camera._transport.request(
            "setsetting",
            operation="set_kelvin",
            params={
                "type": "whitebalance",
                "value": "color_temp",
                "value2": str(kelvin),
            },
        )
        LOGGER.info("set_kelvin k=%s result=%s", kelvin, response.result)
        time.sleep(0.5)
        _read_state(camera, "after_kelvin")
    finally:
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kelvin", type=int)
    args = parser.parse_args()
    if not (MIN_K <= args.kelvin <= MAX_K) or args.kelvin % STEP_K:
        parser.error(f"kelvin must be in {MIN_K}..{MAX_K} in steps of {STEP_K}")
    probe_kelvin(args.kelvin)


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
