"""Single capture verification for the DMC-G7.

Sets raw_fine, re-reads quality, fires exactly one capture (no retries),
then lists the files on the camera (UPnP ContentDirectory Browse, no
download) to confirm that both a JPEG and a RAW file were produced, and
finally restores the original quality. No automatic retry on capture.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET

import requests

from lumix_g7 import LumixCamera, LumixError

PROBE_LOG = "lumix_capture_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
SOAP_URL = f"http://{HOST}:60606/Server0/CDS_control"
SOAP_ACTION = '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'
SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
    "SOAPAction": SOAP_ACTION,
    "User-Agent": "Panasonic Android/1 DM-CP",
}


def _soap_browse(object_id: str = "0", start_index: int = 0, count: int = 200) -> list[dict]:
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" xmlns:pana="urn:schemas-panasonic-com:pana">
   <ObjectID>{object_id}</ObjectID>
   <BrowseFlag>BrowseDirectChildren</BrowseFlag>
   <Filter>*</Filter>
   <StartingIndex>{start_index}</StartingIndex>
   <RequestedCount>{count}</RequestedCount>
   <SortCriteria></SortCriteria>
   <pana:X_FromCP>LumixLink2.0</pana:X_FromCP>
  </u:Browse>
 </s:Body>
</s:Envelope>"""
    try:
        resp = requests.post(SOAP_URL, data=body, headers=SOAP_HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - any SOAP failure is logged, not fatal
        LOGGER.warning("soap_browse_failed object=%s error=%s", object_id, exc)
        return []
    root = ET.fromstring(resp.text)
    result_node = None
    for elem in root.iter():
        if "Result" in elem.tag:
            result_node = elem
            break
    if result_node is None or not result_node.text:
        return []
    items: list[dict] = []
    try:
        didl_root = ET.fromstring(result_node.text)
    except ET.ParseError as exc:
        LOGGER.warning("soap_browse_bad_didl error=%s", exc)
        return []
    for item in didl_root.iter():
        if "item" in item.tag:
            title = next(
                (child.text for child in item if "title" in child.tag),
                None,
            )
            res_url = next(
                (child.text for child in item if "res" in child.tag),
                None,
            )
            items.append({"id": item.get("id"), "title": title, "url": res_url})
    return items


def _list_files(camera: LumixCamera) -> list[dict]:
    for item in _soap_browse():
        LOGGER.info("file_listing entry=%r", item)
    return _soap_browse()


def _camera_command(camera: LumixCamera, value: str, operation: str) -> None:
    try:
        camera._transport.request("camcmd", operation=operation, params={"value": value})
        LOGGER.info("camcmd %s ok", value)
    except LumixError as exc:
        LOGGER.error(
            "camcmd %s failed operation=%s result=%s raw=%r error=%s",
            value,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )


def _read_quality(camera: LumixCamera, stage: str) -> str | None:
    try:
        setting = camera.get_picture_quality()
    except LumixError as exc:
        LOGGER.warning("quality_read stage=%s error=%s", stage, exc)
        return None
    LOGGER.info("quality_read stage=%s raw=%s", stage, setting.raw_value)
    return setting.raw_value


def probe_capture(restore: str) -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_quality(camera, "initial")
        if initial is None:
            LOGGER.error("probe_aborted initial_unreadable")
            return

        try:
            result = camera.set_picture_quality("raw_fine")
        except LumixError as exc:
            LOGGER.error("quality_set_failed error=%s", exc)
            return
        LOGGER.info("quality_set raw_fine result=%s", result.result)
        time.sleep(0.5)
        applied = _read_quality(camera, "after_set")
        if applied != "raw_fine":
            LOGGER.error("probe_aborted quality_not_applied applied=%s", applied)
            return

        _camera_command(camera, "capture", "capture")
        time.sleep(3.0)

        files = _list_files(camera)
        if not files:
            LOGGER.info("file_listing_empty trying_playmode")
            _camera_command(camera, "playmode", "playmode")
            time.sleep(1.5)
            files = _list_files(camera)
            _camera_command(camera, "recmode", "recmode")
            time.sleep(1.0)

        titles = [f["title"] or f["url"] or "" for f in files]
        jpeg = [t for t in titles if t.upper().endswith(".JPG")]
        raw = [t for t in titles if t.upper().endswith(".RW2")]
        LOGGER.info(
            "capture_verification jpeg_count=%s raw_count=%s",
            len(jpeg),
            len(raw),
        )
        if jpeg and raw:
            jpeg_bases = {j.upper().rsplit("/", 1)[-1].rsplit(".", 1)[0] for j in jpeg}
            raw_bases = {r.upper().rsplit("/", 1)[-1].rsplit(".", 1)[0] for r in raw}
            LOGGER.info("capture_verification jpeg_files=%r", jpeg)
            LOGGER.info("capture_verification raw_files=%r", raw)
            paired = sorted(jpeg_bases & raw_bases)
            LOGGER.info(
                "capture_verification paired=%s verdict=%s",
                paired,
                "BOTH_FORMATS_CONFIRMED" if paired else "NO_MATCHING_PAIR",
            )
        else:
            LOGGER.warning(
                "capture_verification missing_format jpeg=%r raw=%r",
                jpeg,
                raw,
            )
    finally:
        try:
            result = camera.set_picture_quality(restore)
            LOGGER.info("quality_restore value=%s result=%s", restore, result.result)
        except LumixError as exc:
            LOGGER.error("quality_restore_failed error=%s", exc)
        time.sleep(0.5)
        restored = _read_quality(camera, "after_restore")
        LOGGER.info("quality_restored value=%s ok=%s", restored, restored == restore)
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
    probe_capture("fine")
