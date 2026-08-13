"""Single shutter value verification for the DMC-G7.

Sets one value, re-reads it and logs the outcome WITHOUT restoring, so
the physical camera display can be checked before the restore step.
No write retries, no capture.
"""

from __future__ import annotations

import argparse
import logging

from lumix_g7 import LumixCamera, LumixError

PROBE_LOG = "lumix_shutter_verify.log"
LOGGER = logging.getLogger(__name__)


def verify(value: str) -> None:
    camera = LumixCamera("192.168.54.1", read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        try:
            result = camera.set_shutter_speed(value)
        except LumixError as exc:
            LOGGER.error(
                "shutter_write_failed operation=%s result=%s raw=%r error=%s",
                getattr(exc, "operation", None),
                getattr(exc, "result", None),
                getattr(exc, "raw_response", None),
                exc,
            )
            raise
        setting = camera.get_shutter_speed()
        LOGGER.info(
            "shutter_set_verify requested=%s write=%s raw=%s display=%s",
            value,
            result.result,
            setting.raw_value,
            setting.display_value,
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
    parser.add_argument("value", type=str)
    args = parser.parse_args()
    verify(args.value)
