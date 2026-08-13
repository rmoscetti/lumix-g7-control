"""Read-only focus/AF-mode state probe for a DMC-G7 (no physical actions)."""

from __future__ import annotations

import logging

from lumix_g7 import LumixCamera, LumixCameraError

LOGGER = logging.getLogger(__name__)


def _read_setting(camera: LumixCamera, name: str) -> str | None:
    try:
        setting = camera.get_setting(name)
    except LumixCameraError as exc:
        LOGGER.info(
            "setting name=%s panasonic_result=%s raw=%r",
            name,
            exc.result,
            exc.raw_response,
        )
        return None
    LOGGER.info("setting name=%s value=%s", name, setting.raw_value)
    return setting.raw_value


def _log_menu_items(camera: LumixCamera) -> None:
    menu = camera.get_current_menu()
    for item_id in ("menu_item_id_focusmode", "menu_item_id_afmode"):
        item = menu.find(item_id)
        LOGGER.info(
            "curmenu item=%s attributes=%r",
            item_id,
            dict(item.attributes) if item is not None else None,
        )


def probe_read_focus_state() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info(
            "probe_connected access=%r keepalive_active=%s",
            camera.access_info,
            camera.keepalive_active,
        )
        state = camera.get_state()
        LOGGER.info("state values=%r", dict(state.values))
        _read_setting(camera, "focusmode")
        _read_setting(camera, "afmode")
        _log_menu_items(camera)
    finally:
        camera.close()
        LOGGER.info(
            "probe_closed state=%s keepalive_active=%s",
            camera.connection_state.value,
            camera.keepalive_active,
        )


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler("lumix_focus_state_probe.log", mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_read_focus_state()
