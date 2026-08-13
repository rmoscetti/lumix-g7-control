"""Reversible shutter speed setting test for the DMC-G7 (mode M).

Reads the current shutter speed, sets the given value once, re-reads to
confirm, restores the original value and re-reads again. No write
retries; on an ambiguous write the current value is re-read to inspect
the outcome.
"""

from __future__ import annotations

import argparse
import logging

from lumix_g7 import LumixCamera, LumixError, ShutterSpeedSetting

PROBE_LOG = "lumix_shutter_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_shutter(camera: LumixCamera, stage: str) -> ShutterSpeedSetting | None:
    try:
        setting = camera.get_shutter_speed()
    except LumixError as exc:
        LOGGER.warning(
            "shutter_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info(
        "shutter_read stage=%s raw=%s display=%s",
        stage,
        setting.raw_value,
        setting.display_value,
    )
    return setting


def probe_shutter(test_value: str, restore_value: str | None) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_shutter(camera, "initial")
        if initial is None:
            raise RuntimeError("shutter test aborted: could not read initial value")
        restore_target: str = restore_value if restore_value is not None else initial.raw_value
        LOGGER.info(
            "shutter_plan initial=%s (%s) test=%s restore_to=%s",
            initial.raw_value,
            initial.display_value,
            test_value,
            restore_target,
        )

        try:
            result = camera.set_shutter_speed(test_value)
        except LumixError as exc:
            LOGGER.error(
                "shutter_write_failed operation=%s result=%s raw=%r error=%s",
                getattr(exc, "operation", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            current = _read_shutter(camera, "after_write_failure")
            if current is not None and current.raw_value != restore_target:
                restore = camera.set_shutter_speed(restore_target)
                LOGGER.warning(
                    "shutter_restored_after_failure result=%s raw=%r",
                    restore.result,
                    restore.raw_response,
                )
            raise
        LOGGER.info("shutter_write result=%s raw=%r", result.result, result.raw_response)

        applied = _read_shutter(camera, "after_write")
        if applied is None:
            raise RuntimeError("shutter test aborted: could not confirm applied value")

        restore = camera.set_shutter_speed(restore_target)
        LOGGER.info("shutter_restore result=%s raw=%r", restore.result, restore.raw_response)
        restored = _read_shutter(camera, "after_restore")
        if restored is None:
            raise RuntimeError("shutter test aborted: could not confirm restored value")

        LOGGER.info(
            "shutter_result initial=%s (%s) test=%s applied=%s (%s) restored=%s ok=%s",
            initial.raw_value,
            initial.display_value,
            test_value,
            applied.raw_value,
            applied.display_value,
            restored.raw_value,
            restored.raw_value == restore_target,
        )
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_value", type=str, default="125")
    parser.add_argument("--restore", type=str, default=None)
    args = parser.parse_args()
    probe_shutter(args.test_value, args.restore)
