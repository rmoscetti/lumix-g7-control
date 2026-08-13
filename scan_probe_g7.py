"""Wider candidate scan on the DMC-G7 binary server (no capture, no download).

Probes a broader set of plausible file names around the last known
sequence number (199-202, folder 100 and 101, DO and P prefixes, JPG/RW2)
on the port-50001 binary server to identify the two files created by the
last capture without downloading them.
"""

from __future__ import annotations

import logging
import time

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_scan_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"

PREFIXES = ("DO", "P")
FOLDERS = ("100", "101")
NUMBERS = ("0199", "0200", "0201", "0202", "0001", "0002")
EXTENSIONS = (".JPG", ".RW2", ".MP4")


def _probe(name: str) -> None:
    url = f"{BINARY_BASE}/{name}"
    try:
        with requests.get(url, stream=True, timeout=10) as resp:
            LOGGER.info(
                "scan_probe name=%s status=%s type=%s size=%s",
                name,
                resp.status_code,
                resp.headers.get("Content-Type"),
                resp.headers.get("Content-Length"),
            )
    except Exception as exc:  # noqa: BLE001 - logged, not fatal
        LOGGER.info("scan_probe name=%s error=%s", name, exc)


def probe_scan() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        hits: list[str] = []
        for prefix in PREFIXES:
            for folder in FOLDERS:
                for number in NUMBERS:
                    for extension in EXTENSIONS:
                        name = f"{prefix}{folder}{number}{extension}"
                        status = requests.head(url := f"{BINARY_BASE}/{name}", timeout=10).status_code
                        if status == 200:
                            hits.append(name)
                            LOGGER.info("scan_hit name=%s", name)
        LOGGER.info("scan_result hits=%r", hits)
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
    probe_scan()
