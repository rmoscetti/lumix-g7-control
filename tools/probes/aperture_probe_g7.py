"""Reversible aperture setting test for the DMC-G7 (mode M).

Reads the current aperture, sets the given value once, re-reads to
confirm, restores the original value and re-reads again. No write
retries; on an ambiguous write the current value is re-read to inspect
the outcome.
"""

from __future__ import annotations

import argparse
import logging

from lumix_g7 import ApertureSetting, LumixCamera, LumixError

PROBE_LOG = "lumix_aperture_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_aperture(camera: LumixCamera, stage: str) -> ApertureSetting | None:
    try:
        setting = camera.get_aperture()
    except LumixError as exc:
        LOGGER.warning(
            "aperture_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info(
        "aperture_read stage=%s raw=%s f_number=%s",
        stage,
        setting.raw_value,
        setting.f_number,
    )
    return setting


def probe_aperture(test_value: int | str, restore_value: str | None) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_aperture(camera, "initial")
        if initial is None:
            raise RuntimeError("aperture test aborted: could not read initial value")
        restore_target: str = restore_value if restore_value is not None else initial.raw_value
        LOGGER.info(
            "aperture_plan initial=%s (f/%s) test=%s restore_to=%s",
            initial.raw_value,
            initial.f_number,
            test_value,
            restore_target,
        )

        try:
            result = camera.set_aperture(test_value)
        except LumixError as exc:
            LOGGER.error(
                "aperture_write_failed operation=%s result=%s raw=%r error=%s",
                getattr(exc, "operation", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            current = _read_aperture(camera, "after_write_failure")
            if current is not None and current.raw_value != restore_target:
                restore = camera.set_aperture(restore_target)
                LOGGER.warning(
                    "aperture_restored_after_failure result=%s raw=%r",
                    restore.result,
                    restore.raw_response,
                )
            raise
        LOGGER.info("aperture_write result=%s raw=%r", result.result, result.raw_response)

        applied = _read_aperture(camera, "after_write")
        if applied is None:
            raise RuntimeError("aperture test aborted: could not confirm applied value")

        restore = camera.set_aperture(restore_target)
        LOGGER.info("aperture_restore result=%s raw=%r", restore.result, restore.raw_response)
        restored = _read_aperture(camera, "after_restore")
        if restored is None:
            raise RuntimeError("aperture test aborted: could not confirm restored value")

        LOGGER.info(
            "aperture_result initial=%s (f/%s) test=%s applied=%s (f/%s) restored=%s ok=%s",
            initial.raw_value,
            initial.f_number,
            test_value,
            applied.raw_value,
            applied.f_number,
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
    parser.add_argument("test_value", type=str, default="8")
    parser.add_argument("--restore", type=str, default=None)
    args = parser.parse_args()
    probe_aperture(args.test_value, args.restore)
