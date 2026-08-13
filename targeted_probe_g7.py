"""Targeted HEAD probes for the DMC-G7 binary server (no download).

Checks the exact candidate names for the RAW file the user read from the
camera display (100-0198) and the likely JPEG pair (100-0199), plus
control checks on known files. Verifies existence, MIME type and size
without downloading.
"""

from __future__ import annotations

import logging
import time

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_targeted_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"

TARGETS = [
    ("DO1000198.JPG", "control known jpeg"),
    ("DO1000183.MP4", "control known video"),
    ("DO1000198.RW2", "raw same number as display 100-198"),
    ("P1000198.RW2", "raw alt prefix"),
    ("DO1000199.JPG", "new jpeg pair (jpseq next)"),
    ("P1000199.JPG", "new jpeg alt prefix"),
    ("DO1000199.RW2", "new raw alternative"),
    ("DO1000198.RAW", "raw alt extension"),
]


def probe_targeted() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for name, note in TARGETS:
            url = f"{BINARY_BASE}/{name}"
            try:
                with requests.get(url, stream=True, timeout=10) as resp:
                    LOGGER.info(
                        "target_probe name=%s note=%s status=%s type=%s size=%s",
                        name,
                        note,
                        resp.status_code,
                        resp.headers.get("Content-Type"),
                        resp.headers.get("Content-Length"),
                    )
            except Exception as exc:  # noqa: BLE001 - logged, not fatal
                LOGGER.info("target_probe name=%s note=%s error=%s", name, note, exc)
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
    probe_targeted()
