"""End-to-end focus position probe using the public lumix_g7 API.

Sequence (single run, no retries): set_focus_position(750, 750) ->
trigger_one_shot_autofocus(). Then the MF-assist-close CGI is sent raw
via _transport (not a public API): it was removed from the library
because the G7 replies err_reject to asst_disp off/pinp and
err_non_support to mf_assist.
"""

from __future__ import annotations

import argparse
import logging

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_e2e_focus_probe.log"
LOGGER = logging.getLogger(__name__)


def probe_e2e_focus(x: int, y: int) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        state = camera.get_state()
        LOGGER.info("state cammode=%s rec=%s", state.camera_mode, state.recording)
        try:
            focus_mode = camera.get_setting("focusmode")
        except LumixCameraError as exc:
            LOGGER.warning("focusmode read failed result=%s raw=%r", exc.result, exc.raw_response)
            focus_mode = None
        LOGGER.info("focusmode=%r", focus_mode.raw_value if focus_mode else None)
        if focus_mode is not None and focus_mode.raw_value != "mf":
            raise RuntimeError(
                "E2E focus probe aborted: focusmode must be 'mf', "
                f"got {focus_mode.raw_value!r}"
            )

        position = camera.set_focus_position(x, y)
        LOGGER.info(
            "focus_position requested=%s/%s confirmed=%s/%s raw=%r",
            position.x,
            position.y,
            position.confirmed_x,
            position.confirmed_y,
            position.raw_response,
        )
        autofocus = camera.trigger_one_shot_autofocus()
        LOGGER.info(
            "oneshot_af result=%s raw=%r", autofocus.result, autofocus.raw_response
        )
        try:
            closed = camera._transport.request(
                "camctrl",
                operation="asst_disp_off",
                params={"type": "asst_disp", "value": "off", "value2": "mf_asst/0/0"},
                csv_results={"ok", "err_reject"},
            )
            LOGGER.info(
                "asst_disp_off result=%s raw=%r",
                closed.result,
                closed.raw_response,
            )
        except LumixError as exc:
            LOGGER.warning(
                "asst_disp_off rejected result=%s raw=%r error=%s",
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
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
    parser = argparse.ArgumentParser(description="E2E focus position probe")
    parser.add_argument("x", nargs="?", type=int, default=750)
    parser.add_argument("y", nargs="?", type=int, default=750)
    args = parser.parse_args()
    probe_e2e_focus(args.x, args.y)
