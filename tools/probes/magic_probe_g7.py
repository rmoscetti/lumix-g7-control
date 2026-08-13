"""Magic-byte check on the DMC-G7 binary server (no full download).

Requests only the first 16 bytes (Range) of DO1000198.JPG, DO1000198.RW2
and DO1000198.RAW to confirm they are distinct files (JPEG FFD8FF vs
TIFF-based RW2 II*) rather than extension aliases of the same object.
"""

from __future__ import annotations

import logging
import time

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_magic_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"

NAMES = [
    "DO1000198.JPG",
    "DO1000198.RW2",
    "DO1000198.RAW",
    "DO1000199.JPG",
    "DO1000199.RW2",
]


def probe_magic() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for name in NAMES:
            url = f"{BINARY_BASE}/{name}"
            try:
                resp = requests.get(url, headers={"Range": "bytes=0-15"}, timeout=10)
                head = resp.content[:16]
                LOGGER.info(
                    "magic_probe name=%s status=%s range=%s head=%r len=%s",
                    name,
                    resp.status_code,
                    resp.headers.get("Content-Range"),
                    head,
                    len(resp.content),
                )
            except Exception as exc:  # noqa: BLE001 - logged, not fatal
                LOGGER.info("magic_probe name=%s error=%s", name, exc)
    finally:
        try:
            camera._transport.request("camcmd", operation="recmode", params={"value": "recmode"})
            LOGGER.info("camcmd recmode ok")
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("recmode_failed error=%s", exc)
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
    probe_magic()
