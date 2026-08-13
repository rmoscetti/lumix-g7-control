"""Download the newest G7 photo (JPEG) to the PC for inspection.

Connects, switches to playmode, downloads the first matching candidate
from the port-50001 binary server, switches back to recmode and reports
size + magic bytes. No capture, no settings changes.
"""

from __future__ import annotations

import io
import logging
import time

import requests

from lumix_g7 import LumixCamera

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"
CANDIDATES = [
    "DO1000199.JPG",
    "DO1000200.JPG",
    "DO1000201.JPG",
    "DO1000198.JPG",
]
OUTPUT = "DO1000199.JPG"
LOGGER = logging.getLogger("photo_download")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def _jpeg_stats(data: bytes) -> dict[str, object]:
    stats: dict[str, object] = {"magic": data[:2]}
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            gray = img.convert("L")
            hist = gray.histogram()
            stats["size"] = img.size
            stats["mean_luma"] = round(
                sum(count * i for i, count in enumerate(hist))
                / (img.size[0] * img.size[1]),
                1,
            )
            stats["black_pixels_percent"] = round(hist[0] * 100.0 / (img.size[0] * img.size[1]), 1)
    except ImportError:
        stats["mean_luma"] = None
    return stats


def main() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        camera._transport.request(
            "camcmd", operation="playmode", params={"value": "playmode"}
        )
        LOGGER.info("playmode ok")
        time.sleep(1.5)

        found = None
        data = b""
        for name in CANDIDATES:
            url = f"{BINARY_BASE}/{name}"
            with requests.get(url, stream=True, timeout=30) as resp:
                LOGGER.info("candidate %s status=%s", name, resp.status_code)
                if resp.status_code == 200:
                    found = name
                    data = resp.content
                    break
                time.sleep(0.3)
        if found is None:
            raise SystemExit("no matching file found on the binary server")

        with open(OUTPUT, "wb") as handle:
            handle.write(data)
        LOGGER.info(
            "downloaded name=%s bytes=%d stats=%s",
            found,
            len(data),
            _jpeg_stats(data),
        )
    finally:
        try:
            camera._transport.request(
                "camcmd", operation="recmode", params={"value": "recmode"}
            )
        except Exception:  # noqa: BLE001 - best effort
            pass
        camera.close()
        LOGGER.info("session closed")


if __name__ == "__main__":
    main()
