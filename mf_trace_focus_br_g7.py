"""Single MF touch_trace position+focus probe for a DMC-G7 set to MF.

Sends camctrl&type=touch_trace start/continue/stop at 750/750, then a single
camcmd&value=oneshot_af, with no retries.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_mf_trace_focus_br_probe.log"
LOGGER = logging.getLogger(__name__)

ACTIONS = [
    {
        "operation": "touch_trace_start",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "start", "value2": "750/750"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=start&value2=750/750",
    },
    {
        "operation": "touch_trace_continue",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "continue", "value2": "750/750"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=continue&value2=750/750",
    },
    {
        "operation": "touch_trace_stop",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "stop", "value2": "750/750"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=stop&value2=750/750",
    },
    {
        "operation": "autofocus_oneshot",
        "mode": "camcmd",
        "params": {"value": "oneshot_af"},
        "url": "http://192.168.54.1/cam.cgi?mode=camcmd&value=oneshot_af",
    },
]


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
    LOGGER.info("setting stage=%s name=%s value=%s", stage, name, setting.raw_value)
    return setting.raw_value


def _log_state(camera: LumixCamera, stage: str) -> None:
    state = camera.get_state()
    LOGGER.info("state stage=%s values=%r", stage, dict(state.values))


def _log_focus_menu(camera: LumixCamera, stage: str) -> None:
    try:
        menu = camera.get_current_menu()
    except LumixError as exc:
        LOGGER.warning("curmenu stage=%s unavailable error=%s", stage, exc)
        return
    for item_id in ("menu_item_id_focusmode", "menu_item_id_afmode"):
        item = menu.find(item_id)
        LOGGER.info(
            "curmenu stage=%s item=%s attributes=%r",
            stage,
            item_id,
            dict(item.attributes) if item is not None else None,
        )


def _send_action(camera: LumixCamera, action: dict[str, Any]) -> LumixError | None:
    started = time.monotonic()
    try:
        response = camera._transport.request(
            action["mode"],
            operation=action["operation"],
            params=action["params"],
            csv_results={"ok"},
        )
    except LumixError as exc:
        LOGGER.error(
            "action operation=%s url=%s http_status=%s panasonic_result=%s "
            "duration=%.3fs raw=%r error=%s",
            action["operation"],
            getattr(exc, "url", None),
            getattr(exc, "http_status", None),
            getattr(exc, "result", None),
            time.monotonic() - started,
            getattr(exc, "raw_response", None),
            exc,
        )
        return exc
    LOGGER.info(
        "action operation=%s url=%s http_status=%d panasonic_result=%s "
        "duration=%.3fs raw=%r",
        action["operation"],
        action["url"],
        response.http_status,
        response.result,
        response.duration_seconds,
        response.raw_response,
    )
    return None


def probe_mf_trace_focus() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    actions_attempted = False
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
                "MF trace+focus probe aborted: focusmode must be 'mf', "
                f"got {focus_mode_before!r}"
            )

        actions_attempted = True
        action_error: LumixError | None = None
        for action in ACTIONS:
            action_error = _send_action(camera, action)
            if action_error is not None:
                break
            time.sleep(0.3)

        time.sleep(1.0)
        _log_state(camera, "after")
        _read_setting(camera, "focusmode", "after")
        _read_setting(camera, "afmode", "after")
        _log_focus_menu(camera, "after")
        if action_error is not None:
            raise action_error
    except LumixError as exc:
        LOGGER.error(
            "probe_lumix_error actions_attempted=%s type=%s operation=%s "
            "http_status=%s duration=%s result=%s raw=%r error=%s",
            actions_attempted,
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
            "probe_closed state=%s keepalive_active=%s actions_attempted=%s",
            camera.connection_state.value,
            camera.keepalive_active,
            actions_attempted,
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
    probe_mf_trace_focus()

