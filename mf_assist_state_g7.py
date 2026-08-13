"""Read-only diagnostic probe for MF assist state on a DMC-G7.

Reads getstate, settings (focusmode, afmode, mf_asst, mf_asst_mag),
the capability asst_disp section and the current menu MF-assist items.
Sends no commands and changes nothing.
"""

from __future__ import annotations

import logging

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_mf_assist_state_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_setting(camera: LumixCamera, name: str) -> None:
    try:
        setting = camera.get_setting(name)
        LOGGER.info("setting name=%s value=%r", name, setting.raw_value)
    except LumixCameraError as exc:
        LOGGER.info(
            "setting name=%s panasonic_result=%s raw=%r",
            name,
            exc.result,
            exc.raw_response,
        )
    except LumixError as exc:
        LOGGER.info("setting name=%s error=%s", name, exc)


def probe_mf_assist_state() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        state = camera.get_state()
        LOGGER.info("state cammode=%s version=%s", state.camera_mode, state.firmware_version)

        for name in ("focusmode", "afmode", "mf_asst", "mf_asst_mag"):
            _read_setting(camera, name)

        try:
            capability = camera.get_capabilities()
            LOGGER.info(
                "capability protocol=%s model=%s",
                capability.protocol_version,
                capability.model_name,
            )
            for spec in capability.camera_specs:
                LOGGER.info("camspec %s", spec)
        except LumixError as exc:
            LOGGER.info("capability error=%s", exc)

        try:
            menu = camera.get_current_menu()
        except LumixError as exc:
            LOGGER.warning("curmenu unavailable error=%s", exc)
        else:
            for item_id in (
                "menu_item_id_focusmode",
                "menu_item_id_afmode",
                "menu_item_id_mf_asst",
                "menu_item_id_mf_asst_mag",
                "menu_item_id_asst_disp",
                "menu_item_id_touch_type",
            ):
                item = menu.find(item_id)
                if item is None:
                    LOGGER.info("curmenu item=%s missing", item_id)
                else:
                    LOGGER.info(
                        "curmenu item=%s attributes=%r",
                        item_id,
                        dict(item.attributes),
                    )
    except LumixError as exc:
        LOGGER.error(
            "probe_lumix_error type=%s operation=%s http_status=%s result=%s raw=%r error=%s",
            type(exc).__name__,
            getattr(exc, "operation", None),
            getattr(exc, "http_status", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        raise
    finally:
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
    probe_mf_assist_state()
