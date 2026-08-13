"""Exif inspection on the DMC-G7 binary server (no full download).

Fetches ~4 KB of DO1000198.JPG and the first bytes of DO1000198.RW2 to
inspect EXIF metadata (camera model, dimensions, maker) and distinguish a
real photo from a server-generated preview, and to confirm the RAW
header.
"""

from __future__ import annotations

import logging
import time
import struct

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_exif_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"

JPEG_PREVIEW_TAGS = {
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x0131: "Software",
    0x0132: "DateTime",
    0xA002: "PixelXDimension",
    0xA003: "PixelYDimension",
}


def _fetch_range(name: str, start: int, length: int, timeout: int) -> bytes:
    url = f"{BINARY_BASE}/{name}"
    resp = requests.get(
        url,
        headers={"Range": f"bytes={start}-{start + length - 1}"},
        timeout=timeout,
    )
    return resp.content


def _parse_exif_meta(data: bytes) -> None:
    if not data.startswith(b"\xff\xd8"):
        LOGGER.info("jpeg_magic absent head=%r", data[:16])
        return
    pos = 2
    segments = {}
    while pos < len(data) - 1:
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker == 0xDA or marker == 0xD9:
            break
        if marker in (0xD8, 0x01):
            pos += 2
            continue
        size = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        payload = data[pos + 4:pos + 2 + size]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            segments["exif"] = payload
        elif marker == 0xE0 and payload.startswith(b"JFIF\x00"):
            segments["jfif"] = True
        pos += 2 + size

    LOGGER.info("jpeg_segments %s", {k: True for k in segments})
    exif = segments.get("exif")
    if not exif:
        LOGGER.info("no_exif_segment")
        return
    tiff = exif[6:]
    if not tiff.startswith(b"II"):
        LOGGER.info("tiff_be_unsupported")
        return
    first_ifd_offset = struct.unpack("<I", tiff[4:8])[0]
    tags: dict[str, str] = {}
    for _ in range(2):
        count = struct.unpack("<H", tiff[first_ifd_offset:first_ifd_offset + 2])[0]
        for i in range(count):
            base = first_ifd_offset + 2 + i * 12
            tag_id = struct.unpack("<H", tiff[base:base + 2])[0]
            field_type = struct.unpack("<H", tiff[base + 2:base + 4])[0]
            value_bytes = tiff[base + 8:base + 12]
            if tag_id not in JPEG_PREVIEW_TAGS:
                continue
            if field_type == 2:
                length = struct.unpack("<I", tiff[base + 4:base + 8])[0]
                if length <= 4:
                    value = value_bytes[: length - 1].decode("latin-1", "replace")
                else:
                    offset = struct.unpack("<I", value_bytes)[0]
                    value = tiff[offset:offset + length - 1].decode("latin-1", "replace")
            elif field_type == 3:
                value = str(struct.unpack("<H", value_bytes[:2])[0])
            elif field_type == 4:
                value = str(struct.unpack("<I", value_bytes)[0])
            else:
                value = f"type{field_type}:{value_bytes.hex()}"
            tags[JPEG_PREVIEW_TAGS[tag_id]] = value
        next_ifd = struct.unpack("<I", tiff[first_ifd_offset + 2 + count * 12:first_ifd_offset + 6 + count * 12])[0]
        if not next_ifd:
            break
        first_ifd_offset = next_ifd
    LOGGER.info("jpeg_exif_tags %s", tags)


def probe_exif() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for name, timeout in [("DO1000198.JPG", 30), ("DO1000198.RW2", 90)]:
            try:
                head = _fetch_range(name, 0, 4096, timeout)
                LOGGER.info(
                    "fetch_probe name=%s len=%s head=%r",
                    name,
                    len(head),
                    head[:32],
                )
                if name.endswith(".JPG"):
                    _parse_exif_meta(head)
            except Exception as exc:  # noqa: BLE001 - logged, not fatal
                LOGGER.info("fetch_probe name=%s error=%s", name, exc)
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
    probe_exif()
