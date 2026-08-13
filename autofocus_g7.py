"""Manual one-shot autofocus probe for a DMC-G7 already set to MF."""

from __future__ import annotations

import logging
import time
from typing import Any

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_autofocus_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_setting(camera: LumixCamera, name: str, stage: str) -> str | None:
    try:
        setting = camera.get_setting(name)
    except LumixCameraError as exc:
        LOGGER.info(
            "setting stage=%s name=%s panasonic_result=%s raw=%r",
            stage,
            name,
            exc.result,
            exc.raw_response,
        )
        return None
    LOGGER.info(
        "setting stage=%s name=%s value=%s",
        stage,
        name,
        setting.raw_value,
    )
    return setting.raw_value


def _log_state(camera: LumixCamera, stage: str) -> None:
    state = camera.get_state()
    LOGGER.info("state stage=%s values=%r", stage, dict(state.values))


def _log_focus_menu(camera: LumixCamera, stage: str) -> None:
    menu = camera.get_current_menu()
    for item_id in ("menu_item_id_focusmode", "menu_item_id_afmode"):
        item = menu.find(item_id)
        LOGGER.info(
            "curmenu stage=%s item=%s attributes=%r",
            stage,
            item_id,
            dict(item.attributes) if item is not None else None,
        )


def probe_one_shot_autofocus() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    action_attempted = False
    try:
        camera.connect()
        LOGGER.info(
            "probe_connected access=%r keepalive_active=%s",
            camera.access_info,
            camera.keepalive_active,
        )

        _log_state(camera, "before")
        focus_mode_before = _read_setting(camera, "focusmode", "before")
        _read_setting(camera, "afmode", "before")
        _log_focus_menu(camera, "before")
        if focus_mode_before != "mf":
            raise RuntimeError(
                "One-shot AF probe aborted: focusmode must be 'mf', "
                f"got {focus_mode_before!r}"
            )

        action_attempted = True
        action_error: LumixError | None = None
        action_started = time.monotonic()
        try:
            action_result: Any = camera.trigger_one_shot_autofocus()
        except LumixError as exc:
            action_error = exc
            LOGGER.error(
                "action mode=camcmd value=oneshot_af url=%s http_status=%s "
                "panasonic_result=%s duration=%.3fs raw=%r error=%s",
                getattr(exc, "url", None),
                getattr(exc, "http_status", None),
                getattr(exc, "result", None),
                time.monotonic() - action_started,
                getattr(exc, "raw_response", None),
                exc,
            )
        else:
            LOGGER.info(
                "action mode=camcmd value=oneshot_af url=%s http_status=%d "
                "panasonic_result=%s duration=%.3fs raw=%r",
                "http://192.168.54.1/cam.cgi?mode=camcmd&value=oneshot_af",
                action_result.http_status,
                action_result.result,
                action_result.duration_seconds,
                action_result.raw_response,
            )

        time.sleep(1.0)
        _log_state(camera, "after")
        _read_setting(camera, "focusmode", "after")
        _read_setting(camera, "afmode", "after")
        _log_focus_menu(camera, "after")
        if action_error is not None:
            raise action_error
    except LumixError as exc:
        LOGGER.error(
            "probe_lumix_error action_attempted=%s type=%s operation=%s "
            "http_status=%s duration=%s result=%s raw=%r error=%s",
            action_attempted,
            type(exc).__name__,
            getattr(exc, "operation", None),
            getattr(exc, "http_status", None),
            getattr(exc, "duration_seconds", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        raise
    finally:
        camera.close()
        LOGGER.info(
            "probe_closed state=%s keepalive_active=%s action_attempted=%s",
            camera.connection_state.value,
            camera.keepalive_active,
            action_attempted,
        )


if __name__ == "__main__":
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_one_shot_autofocus()
