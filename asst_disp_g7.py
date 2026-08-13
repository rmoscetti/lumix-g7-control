"""MF assist pinp/full display toggle probe for a DMC-G7 set to MF.

Sequence: asst_disp pinp -> touch_trace start/continue/stop at 750/500
-> asst_disp full. Single run, no retries.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_asst_disp_probe.log"
LOGGER = logging.getLogger(__name__)

ACTIONS = [
    {
        "operation": "asst_disp_pinp",
        "mode": "camctrl",
        "params": {"type": "asst_disp", "value": "pinp", "value2": "mf_asst/0/0"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=asst_disp&value=pinp&value2=mf_asst/0/0",
    },
    {
        "operation": "touch_trace_start",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "start", "value2": "750/500"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=start&value2=750/500",
    },
    {
        "operation": "touch_trace_continue",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "continue", "value2": "750/500"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=continue&value2=750/500",
    },
    {
        "operation": "touch_trace_stop",
        "mode": "camctrl",
        "params": {"type": "touch_trace", "value": "stop", "value2": "750/500"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=touch_trace&value=stop&value2=750/500",
    },
    {
        "operation": "asst_disp_full",
        "mode": "camctrl",
        "params": {"type": "asst_disp", "value": "full", "value2": "mf_asst/0/0"},
        "url": "http://192.168.54.1/cam.cgi?mode=camctrl&type=asst_disp&value=full&value2=mf_asst/0/0",
    },
]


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


def probe_asst_disp() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    actions_attempted = False
    try:
        camera.connect()
        LOGGER.info(
            "probe_connected access=%r keepalive_active=%s",
            camera.access_info,
            camera.keepalive_active,
        )
        try:
            focus_mode = camera.get_setting("focusmode")
        except LumixCameraError as exc:
            LOGGER.warning(
                "focusmode read failed result=%s raw=%r", exc.result, exc.raw_response
            )
            focus_mode = None
        LOGGER.info(
            "focusmode=%r", focus_mode.raw_value if focus_mode else None
        )
        if focus_mode is not None and focus_mode.raw_value != "mf":
            raise RuntimeError(
                "asst_disp probe aborted: focusmode must be 'mf', "
                f"got {focus_mode.raw_value!r}"
            )

        actions_attempted = True
        action_error: LumixError | None = None
        for action in ACTIONS:
            action_error = _send_action(camera, action)
            if action_error is not None:
                break
            time.sleep(0.3)

        if action_error is not None:
            raise action_error
    except LumixError as exc:
        LOGGER.error(
            "probe_lumix_error actions_attempted=%s type=%s operation=%s "
            "http_status=%s result=%s raw=%r error=%s",
            actions_attempted,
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
        LOGGER.info(
            "probe_closed state=%s actions_attempted=%s",
            camera.connection_state.value,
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
    probe_asst_disp()
