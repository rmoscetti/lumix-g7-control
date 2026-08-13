"""UPnP ContentDirectory exploration for the DMC-G7 (no capture).

Switches to playmode, inspects the ContentDirectory structure (root
metadata, containers, SystemUpdateID), attempts a non-cached refresh of
the file list and reports every container/item found. Returns to record
mode at the end.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_cds_explore.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
SOAP_URL = f"http://{HOST}:60606/Server0/CDS_control"
SOAP_ACTION = '"urn:schemas-upnp-org:service:ContentDirectory:1#%s"'
SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
    "User-Agent": "Panasonic Android/1 DM-CP",
}


def _post(soap_action: str, body: str) -> tuple[str, int]:
    headers = {**SOAP_HEADERS, "SOAPAction": SOAP_ACTION % soap_action}
    try:
        resp = requests.post(SOAP_URL, data=body, headers=headers, timeout=30)
        return resp.text, resp.status_code
    except Exception as exc:  # noqa: BLE001 - logged, not fatal
        LOGGER.warning("soap_%s_http_error error=%s", soap_action, exc)
        return "", 0


def _browse(object_id: str, flag: str, start: int = 0, count: int = 50) -> tuple[str, int]:
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" xmlns:pana="urn:schemas-panasonic-com:pana">
   <ObjectID>{object_id}</ObjectID>
   <BrowseFlag>{flag}</BrowseFlag>
   <Filter>*</Filter>
   <StartingIndex>{start}</StartingIndex>
   <RequestedCount>{count}</RequestedCount>
   <SortCriteria></SortCriteria>
   <pana:X_FromCP>LumixLink2.0</pana:X_FromCP>
  </u:Browse>
 </s:Body>
</s:Envelope>"""
    return _post("Browse", body)


def _get_system_update_id() -> str:
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body><u:GetSystemUpdateID xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1"></u:GetSystemUpdateID></s:Body>
</s:Envelope>"""
    return _post("GetSystemUpdateID", body)[0]


def _find_value(xml_text: str, tag_suffix: str) -> str | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    for elem in root.iter():
        if elem.tag.endswith(tag_suffix) and elem.text:
            return elem.text
    return None


def _dump_didl(didl_text: str) -> None:
    try:
        root = ET.fromstring(didl_text)
    except ET.ParseError as exc:
        LOGGER.warning("bad_didl error=%s", exc)
        return
    for node in root.iter():
        if not node.tag.endswith(("item", "container")):
            continue
        title = None
        res_url = None
        res_size = None
        mime = None
        for child in node:
            if child.tag.endswith("title") and child.text:
                title = child.text
            elif child.tag.endswith("res"):
                res_url = child.text
                res_size = child.get("size")
                mime = child.get("protocolInfo")
        LOGGER.info(
            "cds_entry tag=%s id=%s title=%s url=%s mime=%s size=%s",
            node.tag.rsplit("}", 1)[-1],
            node.get("id"),
            title,
            res_url,
            mime,
            res_size,
        )


def probe_cds() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        suid = _get_system_update_id()
        LOGGER.info("system_update_id_initial=%r", _find_value(suid, "Id"))

        xml_text, code = _browse("0", "BrowseMetadata")
        LOGGER.info("root_metadata code=%s title=%s id=%s", code, _find_value(xml_text, "title"), _find_value(xml_text, "id"))
        _dump_didl(xml_text)

        xml_text, code = _browse("0", "BrowseDirectChildren", 0, 200)
        LOGGER.info("root_children code=%s total=%s", code, _find_value(xml_text, "TotalMatches"))
        _dump_didl(xml_text)

        for object_id in ("photo", "video", "dcim", "100", "101"):
            xml_text, code = _browse(object_id, "BrowseMetadata")
            LOGGER.info(
                "container_metadata object=%s code=%s title=%s",
                object_id,
                code,
                _find_value(xml_text, "title"),
            )

        suid_after = _get_system_update_id()
        LOGGER.info(
            "system_update_id_after=%r changed=%s",
            _find_value(suid_after, "Id"),
            _find_value(suid, "Id") != _find_value(suid_after, "Id"),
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
    probe_cds()
