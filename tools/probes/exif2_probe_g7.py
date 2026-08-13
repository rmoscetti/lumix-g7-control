"""Decisive EXIF inspection for DO1000198 on the DMC-G7 (no full download).

Fetches ~64 KB (metadata-sized) of DO1000198.JPG and parses the EXIF
IFD0: camera model, date/time, software and pixel dimensions. The date
decides whether the JPEG is from today's capture (pair) or a pre-existing
photo / server-generated preview.
"""

from __future__ import annotations

import logging
import time
import struct

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_exif2_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"

EXIF_TAGS = {
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x0131: "Software",
    0x0132: "DateTime",
    0x9003: "DateTimeOriginal",
    0x9004: "DateTimeDigitized",
    0xA002: "PixelXDimension",
    0xA003: "PixelYDimension",
    0x0100: "ImageWidth",
    0x0101: "ImageLength",
}


def _fetch_range(name: str, start: int, length: int, timeout: int) -> bytes:
    resp = requests.get(
        f"{BINARY_BASE}/{name}",
        headers={"Range": f"bytes={start}-{start + length - 1}"},
        timeout=timeout,
    )
    return resp.content


def _safe_unpack(fmt: str, data: bytes, offset: int) -> int | None:
    size = struct.calcsize(fmt)
    if offset < 0 or offset + size > len(data):
        return None
    return struct.unpack(fmt, data[offset:offset + size])[0]


def _read_string(tiff: bytes, offset: int, length: int) -> str | None:
    if offset + length > len(tiff):
        return None
    return tiff[offset:offset + length - 1].decode("latin-1", "replace")


def _parse_exif(data: bytes) -> None:
    if not data.startswith(b"\xff\xd8"):
        LOGGER.info("not_a_jpeg head=%r", data[:16])
        return
    pos = 2
    exif_payload = None
    while pos < len(data) - 1:
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker in (0xD8, 0x01):
            pos += 2
            continue
        if marker in (0xDA, 0xD9):
            break
        size = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        payload = data[pos + 4:pos + 2 + size]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            exif_payload = payload
            break
        pos += 2 + size
    if exif_payload is None:
        LOGGER.info("no_exif_segment")
        return
    tiff = exif_payload[6:]
    if not tiff.startswith(b"II"):
        LOGGER.info("tiff_be_unsupported")
        return
    ifd_offset = struct.unpack("<I", tiff[4:8])[0]
    tags: dict[str, str] = {}
    for _ in range(2):
        count = _safe_unpack("<H", tiff, ifd_offset)
        if count is None:
            break
        for i in range(count):
            base = ifd_offset + 2 + i * 12
            tag_id = _safe_unpack("<H", tiff, base)
            field_type = _safe_unpack("<H", tiff, base + 2)
            length = _safe_unpack("<I", tiff, base + 4)
            value_bytes = tiff[base + 8:base + 12]
            if tag_id is None or field_type is None or tag_id not in EXIF_TAGS:
                continue
            if field_type == 2 and length is not None:
                value = _read_string(tiff, _safe_unpack("<I", tiff, base + 8) or 0, length)
            elif field_type == 3:
                value = str(struct.unpack("<H", value_bytes[:2])[0])
            elif field_type == 4:
                value = str(struct.unpack("<I", value_bytes)[0])
            else:
                value = value_bytes.hex()
            tags[EXIF_TAGS[tag_id]] = value or "?"
        next_ifd = _safe_unpack("<I", tiff, ifd_offset + 2 + count * 12)
        if not next_ifd:
            break
        ifd_offset = next_ifd
    LOGGER.info("jpeg_exif_tags %s", tags)


def probe_exif2() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for name in ("DO1000198.JPG", "DO1000198.RW2"):
            try:
                head = _fetch_range(name, 0, 65536, 90)
                LOGGER.info("fetch_probe name=%s len=%s", name, len(head))
                if name.endswith(".JPG"):
                    _parse_exif(head)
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
    probe_exif2()
