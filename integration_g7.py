"""Manual DMC-G7 integration test. Not included in unit-test discovery."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from lumix_g7 import (
    LumixCamera,
    LumixCameraError,
    LumixConnectionError,
    LumixError,
    LumixProtocolError,
    LumixTimeoutError,
)

PROBE_LOG = "lumix_readonly_probe.log"


def _probe_call(
    logger: logging.Logger,
    name: str,
    operation: Callable[[], Any],
) -> Any | None:
    error: LumixError | None = None
    category = "lumix_error"
    try:
        result = operation()
    except LumixTimeoutError as caught:
        error = caught
        category = "timeout"
    except LumixConnectionError as caught:
        error = caught
        category = (
            "http_error" if caught.http_status is not None else "transport_error"
        )
    except LumixCameraError as caught:
        error = caught
        category = "panasonic_error"
    except LumixProtocolError as caught:
        error = caught
        category = "unexpected_protocol"
    except LumixError as caught:
        error = caught
    except Exception:
        logger.exception("probe_failed name=%s category=unexpected_error", name)
        return None
    else:
        parsed = repr(result)
        logger.info(
            "probe_ok name=%s parsed_type=%s parsed=%s",
            name,
            type(result).__name__,
            parsed[:1000],
        )
        return result

    assert error is not None
    logger.error(
        "probe_failed name=%s category=%s error=%s raw=%r",
        name,
        category,
        error,
        getattr(error, "raw_response", None),
    )
    return None


def probe_read_only(*, resume: bool = False) -> None:
    """Run each read-only response parser once against a connected DMC-G7."""
    logger = logging.getLogger(__name__)
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        logger.info(
            "probe_connected access=%r keepalive_active=%s",
            camera.access_info,
            camera.keepalive_active,
        )
        if not resume:
            _probe_call(logger, "get_state", camera.get_state)
        setting_names = ("focusmode",) if resume else (
            "iso",
            "shtrspeed",
            "focal",
            "quality",
            "videoquality",
            "afmode",
            "focusmode",
        )
        for name in setting_names:
            _probe_call(
                logger,
                f"get_setting({name})",
                lambda name=name: camera.get_setting(name),
            )

        _probe_call(logger, "get_iso", camera.get_iso)
        _probe_call(logger, "get_shutter_speed", camera.get_shutter_speed)
        _probe_call(logger, "get_aperture", camera.get_aperture)
        _probe_call(logger, "get_picture_quality", camera.get_picture_quality)
        _probe_call(logger, "get_capabilities", camera.get_capabilities)
        _probe_call(logger, "get_current_menu", camera.get_current_menu)
        _probe_call(logger, "get_all_menu", camera.get_all_menu)
        _probe_call(logger, "get_lens_info", camera.get_lens_info)
    finally:
        camera.close()
        logger.info(
            "probe_closed state=%s keepalive_active=%s",
            camera.connection_state.value,
            camera.keepalive_active,
        )


def run(duration: float = 35.0) -> None:
    camera = LumixCamera("192.168.54.1")
    started = time.monotonic()
    try:
        camera.connect()
        while time.monotonic() - started < duration:
            time.sleep(1.0)
        state = camera.get_state()
        logging.getLogger(__name__).info(
            "integration_complete duration=%.3fs mode=%s last_heartbeat=%s",
            time.monotonic() - started,
            state.camera_mode,
            camera.last_heartbeat_at,
        )
    finally:
        camera.close()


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
    probe_read_only()
