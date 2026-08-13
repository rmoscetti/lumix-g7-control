"""Focus-position grid sweep probe for a DMC-G7 set to MF.

Scans candidate touch_trace positions along X (y=500 fixed) and along Y
(x=500 fixed) and records the coordinates the camera confirms in its
CSV response (ok,<x>,<y>). Single run, no retries, no autofocus.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from lumix_g7 import LumixCamera, LumixCameraError, LumixError

PROBE_LOG = "lumix_grid_sweep_probe.log"
LOGGER = logging.getLogger(__name__)

SWEEP_STEP = 50
SWEEP_POINTS = list(range(0, 1001, SWEEP_STEP))


def _trace_to(camera: LumixCamera, x: int, y: int, label: str) -> tuple[int, int] | None:
    value2 = f"{x}/{y}"
    confirmed: tuple[int, int] | None = None
    for stage in ("start", "continue", "stop"):
        try:
            response = camera._transport.request(
                "camctrl",
                operation=f"grid_{label}_{stage}",
                params={"type": "touch_trace", "value": stage, "value2": value2},
                csv_results={"ok"},
            )
        except LumixError as exc:
            LOGGER.error(
                "grid point=%s stage=%s http_status=%s result=%s raw=%r error=%s",
                label,
                stage,
                getattr(exc, "http_status", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            return None
        if response.csv_fields is not None and len(response.csv_fields) >= 3:
            try:
                confirmed = (int(response.csv_fields[1]), int(response.csv_fields[2]))
            except ValueError:
                pass
        time.sleep(0.3)
    return confirmed


def probe_grid_sweep() -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        try:
            focus_mode = camera.get_setting("focusmode")
        except LumixCameraError as exc:
            LOGGER.warning(
                "focusmode read failed result=%s raw=%r", exc.result, exc.raw_response
            )
            focus_mode = None
        LOGGER.info("focusmode=%r", focus_mode.raw_value if focus_mode else None)
        if focus_mode is not None and focus_mode.raw_value != "mf":
            raise RuntimeError(
                "grid sweep aborted: focusmode must be 'mf', "
                f"got {focus_mode.raw_value!r}"
            )

        LOGGER.info("sweep_x_start x_candidates=%s y_fixed=500", SWEEP_POINTS)
        for x in SWEEP_POINTS:
            confirmed = _trace_to(camera, x, 500, f"x{x}")
            LOGGER.info(
                "sweep_x input=%d/500 confirmed=%s",
                x,
                f"{confirmed[0]}/{confirmed[1]}" if confirmed else None,
            )

        LOGGER.info("sweep_y_start y_candidates=%s x_fixed=500", SWEEP_POINTS)
        for y in SWEEP_POINTS:
            confirmed = _trace_to(camera, 500, y, f"y{y}")
            LOGGER.info(
                "sweep_y input=500/%d confirmed=%s",
                y,
                f"{confirmed[0]}/{confirmed[1]}" if confirmed else None,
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
    probe_grid_sweep()
