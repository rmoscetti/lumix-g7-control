"""New-file identification for the DMC-G7 (no capture, no download).

After a known capture whose files the UPnP listing hides, probes the
binary HTTP port (50001) with HEAD requests on candidate names following
the last known sequence number, plus tries alternate cam.cgi getinfo
types. Confirms the newest files and their extensions without
downloading them.
"""

from __future__ import annotations

import logging
import time

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_file_id_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"
BASE_URL = f"http://{HOST}/cam.cgi"

CANDIDATES = [
    "DO1000199.JPG",
    "DO1000199.RW2",
    "DO1000200.JPG",
    "DO1000200.RW2",
    "DO1000201.JPG",
    "DO1000201.RW2",
    "P1000199.JPG",
    "P1000199.RW2",
    "P1000200.JPG",
    "P1000200.RW2",
    "P1000201.JPG",
    "P1000201.RW2",
]

GETINFO_TYPES = [
    "filelist",
    "files",
    "folder",
    "folderlist",
    "sdinfo",
    "cardinfo",
    "storage",
    "sysinfo",
    "media",
    "photoinfo",
]


def _probe_head(name: str) -> None:
    url = f"{BINARY_BASE}/{name}"
    try:
        resp = requests.head(url, timeout=10)
    except Exception as exc:  # noqa: BLE001 - logged, not fatal
        LOGGER.info("head_probe name=%s error=%s", name, exc)
        return
    if resp.status_code == 405:
        try:
            with requests.get(url, stream=True, timeout=10) as get_resp:
                LOGGER.info(
                    "head_probe name=%s status=%s type=%s size=%s (get fallback)",
                    name,
                    get_resp.status_code,
                    get_resp.headers.get("Content-Type"),
                    get_resp.headers.get("Content-Length"),
                )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("head_probe name=%s get_fallback_error=%s", name, exc)
            return
    LOGGER.info(
        "head_probe name=%s status=%s type=%s size=%s",
        name,
        resp.status_code,
        resp.headers.get("Content-Type"),
        resp.headers.get("Content-Length"),
    )


def probe_file_id() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        try:
            resp = requests.get(BINARY_BASE + "/", timeout=10)
            LOGGER.info("binary_root status=%s type=%s len=%s", resp.status_code, resp.headers.get("Content-Type"), len(resp.content))
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("binary_root error=%s", exc)

        for name in CANDIDATES:
            _probe_head(name)

        for info_type in GETINFO_TYPES:
            try:
                resp = requests.get(
                    BASE_URL,
                    params={"mode": "getinfo", "type": info_type},
                    timeout=10,
                )
                snippet = resp.text.replace("\r\n", " ")[:120]
                LOGGER.info("getinfo_type %s status=%s snippet=%r", info_type, resp.status_code, snippet)
            except Exception as exc:  # noqa: BLE001
                LOGGER.info("getinfo_type %s error=%s", info_type, exc)
            time.sleep(0.3)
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
    probe_file_id()
