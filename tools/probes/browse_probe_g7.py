"""Paged UPnP file listing for the DMC-G7 (no capture, no download).

Switches to playmode, pages through the ContentDirectory Browse results
to collect every file entry, reports JPEG/RAW counts and the newest
matching pair, then returns to record mode. For post-capture
verification.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_browse_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
SOAP_URL = f"http://{HOST}:60606/Server0/CDS_control"
SOAP_ACTION = '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'
SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
    "SOAPAction": SOAP_ACTION,
    "User-Agent": "Panasonic Android/1 DM-CP",
}
PAGE = 200


def _soap_browse(object_id: str, start_index: int) -> tuple[list[dict], int]:
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" xmlns:pana="urn:schemas-panasonic-com:pana">
   <ObjectID>{object_id}</ObjectID>
   <BrowseFlag>BrowseDirectChildren</BrowseFlag>
   <Filter>*</Filter>
   <StartingIndex>{start_index}</StartingIndex>
   <RequestedCount>{PAGE}</RequestedCount>
   <SortCriteria></SortCriteria>
   <pana:X_FromCP>LumixLink2.0</pana:X_FromCP>
  </u:Browse>
 </s:Body>
</s:Envelope>"""
    try:
        resp = requests.post(SOAP_URL, data=body, headers=SOAP_HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - logged, not fatal
        LOGGER.warning("soap_browse_failed object=%s index=%s error=%s", object_id, start_index, exc)
        return [], 0
    root = ET.fromstring(resp.text)
    total = 0
    result_node = None
    for elem in root.iter():
        if "Result" in elem.tag:
            result_node = elem
        elif "TotalMatches" in elem.tag and elem.text:
            try:
                total = int(elem.text)
            except ValueError:
                total = 0
    if result_node is None or not result_node.text:
        return [], total
    items: list[dict] = []
    try:
        didl_root = ET.fromstring(result_node.text)
    except ET.ParseError as exc:
        LOGGER.warning("soap_browse_bad_didl error=%s", exc)
        return [], total
    for item in didl_root.iter():
        if "item" in item.tag:
            title = next((child.text for child in item if "title" in child.tag), None)
            res_url = next((child.text for child in item if "res" in child.tag), None)
            items.append({"id": item.get("id"), "title": title, "url": res_url})
    return items, total


def probe_browse() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    all_files: list[dict] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for start in range(0, 2000, PAGE):
            page, total = _soap_browse("0", start)
            all_files.extend(page)
            LOGGER.info("browse_page index=%s entries=%s total=%s", start, len(page), total)
            if not page or (total and start + len(page) >= total) or len(page) < PAGE:
                break

        LOGGER.info("browse_complete entries=%s", len(all_files))
        titles = [f["title"] or "" for f in all_files]
        for t in titles:
            LOGGER.info("file_entry %s", t)
        jpeg = [t for t in titles if t.upper().endswith(".JPG")]
        raw = [t for t in titles if t.upper().endswith(".RW2")]
        LOGGER.info("capture_verification jpeg_count=%s raw_count=%s", len(jpeg), len(raw))
        jpeg_bases = {j.upper().rsplit("/", 1)[-1].rsplit(".", 1)[0] for j in jpeg}
        raw_bases = {r.upper().rsplit("/", 1)[-1].rsplit(".", 1)[0] for r in raw}
        paired = sorted(jpeg_bases & raw_bases)
        LOGGER.info(
            "capture_verification paired=%s verdict=%s",
            paired,
            "BOTH_FORMATS_CONFIRMED" if paired else "NO_MATCHING_PAIR",
        )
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
    probe_browse()
