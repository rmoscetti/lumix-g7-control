"""Reversible ISO setting test for the DMC-G7 (mode M).

Reads the current ISO, sets the given value once, re-reads to confirm,
restores the original value and re-reads again. No write retries; on an
ambiguous write the current value is re-read to inspect the outcome.
"""

from __future__ import annotations

import argparse
import logging

from lumix_g7 import IsoSetting, LumixCamera, LumixError

PROBE_LOG = "lumix_iso_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_iso(camera: LumixCamera, stage: str) -> IsoSetting | None:
    try:
        setting = camera.get_iso()
    except LumixError as exc:
        LOGGER.warning(
            "iso_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info("iso_read stage=%s raw=%s auto=%s", stage, setting.raw_value, setting.automatic)
    return setting


def probe_iso(test_value: int | str, restore_value: int | str | None) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_iso(camera, "initial")
        if initial is None:
            raise RuntimeError("ISO test aborted: could not read initial ISO")
        restore_target: int | str = (
            restore_value if restore_value is not None else initial.raw_value
        )
        LOGGER.info(
            "iso_plan initial=%s test=%s restore_to=%s",
            initial.raw_value,
            test_value,
            restore_target,
        )

        try:
            result = camera.set_iso(test_value)
        except LumixError as exc:
            LOGGER.error(
                "iso_write_failed operation=%s result=%s raw=%r error=%s",
                getattr(exc, "operation", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            current = _read_iso(camera, "after_write_failure")
            if current is not None and current.raw_value != restore_target:
                restore = camera.set_iso(restore_target)
                LOGGER.warning(
                    "iso_restored_after_failure result=%s raw=%r",
                    restore.result,
                    restore.raw_response,
                )
            raise
        LOGGER.info(
            "iso_write result=%s raw=%r", result.result, result.raw_response
        )

        applied = _read_iso(camera, "after_write")
        if applied is None:
            raise RuntimeError("ISO test aborted: could not confirm applied ISO")

        restore = camera.set_iso(restore_target)
        LOGGER.info(
            "iso_restore result=%s raw=%r", restore.result, restore.raw_response
        )
        restored = _read_iso(camera, "after_restore")
        if restored is None:
            raise RuntimeError("ISO test aborted: could not confirm restored ISO")

        LOGGER.info(
            "iso_result initial=%s test=%s applied=%s restored=%s ok=%s",
            initial.raw_value,
            test_value,
            applied.raw_value,
            restored.raw_value,
            restored.raw_value == str(restore_target),
        )
    except LumixError as exc:
        LOGGER.error(
            "probe_lumix_error type=%s operation=%s result=%s raw=%r error=%s",
            type(exc).__name__,
            getattr(exc, "operation", None),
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_value", type=str, default="1600", nargs="?")
    parser.add_argument("--restore", type=str, default=None)
    args = parser.parse_args()
    try:
        test_value: int | str = int(args.test_value)
    except ValueError:
        test_value = args.test_value
    restore_value: int | str | None = None
    if args.restore is not None:
        try:
            restore_value = int(args.restore)
        except ValueError:
            restore_value = args.restore
    probe_iso(test_value, restore_value)
