"""SOAP service enumeration for the DMC-G7 (no capture, no download).

Fetches the UPnP device description and the ContentDirectory service
description (SCPD), lists all SOAP actions, and invokes any plausible
refresh/re-scan vendor action to force a non-cached file list.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_scpd_probe.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
DEVICE_URLS = [
    f"http://{HOST}:60606/",
    f"http://{HOST}:60606/Server0/description.xml",
    f"http://{HOST}:60606/Server0/DeviceDescription.xml",
    f"http://{HOST}:60606/Server0/CDS_control/description.xml",
    f"http://{HOST}:60606/Server0/CDS_control",
]

NS = {
    "s": "http://schemas.xmlsoap.org/soap/envelope/",
    "u": "urn:schemas-upnp-org:service:ContentDirectory:1",
    "pana": "urn:schemas-panasonic-com:pana",
}


def _fetch(url: str) -> str:
    try:
        resp = requests.get(url, timeout=10)
        return resp.text if resp.status_code == 200 else ""
    except Exception:  # noqa: BLE001
        return ""


def _invoke_action(action: str, body: str) -> str:
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": f'"urn:schemas-upnp-org:service:ContentDirectory:1#{action}"',
        "User-Agent": "Panasonic Android/1 DM-CP",
    }
    try:
        resp = requests.post(
            f"http://{HOST}:60606/Server0/CDS_control",
            data=body,
            headers=headers,
            timeout=30,
        )
        return f"status={resp.status_code} body={resp.text[:200]!r}"
    except Exception as exc:  # noqa: BLE001
        return f"error={exc}"


def probe_scpd() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        for url in DEVICE_URLS:
            text = _fetch(url)
            LOGGER.info("device_url %s len=%s snippet=%r", url, len(text), text[:150])

        scpd = _fetch(f"http://{HOST}:60606/Server0/CDS_control/scpd.xml")
        if not scpd:
            scpd = _fetch(f"http://{HOST}:60606/Server0/CDS_scpd.xml")
        LOGGER.info("scpd_len=%s", len(scpd))
        if scpd:
            try:
                root = ET.fromstring(scpd)
            except ET.ParseError as exc:
                LOGGER.warning("scpd_parse_error error=%s", exc)
                root = None
            if root is not None:
                for action in root.iter():
                    if action.tag.endswith("action"):
                        name = None
                        for child in action:
                            if child.tag.endswith("name"):
                                name = child.text
                        LOGGER.info("scpd_action %s", name)
                        if name:
                            for argument in action.iter():
                                if argument.tag.endswith("argument"):
                                    a_name = None
                                    for child in argument:
                                        if child.tag.endswith("name"):
                                            a_name = child.text
                                    LOGGER.info("scpd_action %s arg=%s", name, a_name)

        for action, body in [
            (
                "X_Refresh",
                '<?xml version="1.0" encoding="utf-8"?>'
                f'<s:Envelope xmlns:s="{NS["s"]}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                f'<s:Body><u:X_Refresh xmlns:u="{NS["u"]}"></u:X_Refresh></s:Body></s:Envelope>',
            ),
            (
                "X_ReScan",
                '<?xml version="1.0" encoding="utf-8"?>'
                f'<s:Envelope xmlns:s="{NS["s"]}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                f'<s:Body><u:X_ReScan xmlns:u="{NS["u"]}"></u:X_ReScan></s:Body></s:Envelope>',
            ),
            (
                "GetSortCapabilities",
                '<?xml version="1.0" encoding="utf-8"?>'
                f'<s:Envelope xmlns:s="{NS["s"]}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                f'<s:Body><u:GetSortCapabilities xmlns:u="{NS["u"]}"></u:GetSortCapabilities></s:Body></s:Envelope>',
            ),
        ]:
            LOGGER.info("vendor_action %s -> %s", action, _invoke_action(action, body))

        LOGGER.info("browse_total_after_actions=%s", _browse_total())
    finally:
        try:
            camera._transport.request("camcmd", operation="recmode", params={"value": "recmode"})
            LOGGER.info("camcmd recmode ok")
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("recmode_failed error=%s", exc)
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


def _browse_total() -> int:
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="{NS['s']}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="{NS['u']}" xmlns:pana="{NS['pana']}">
   <ObjectID>0</ObjectID>
   <BrowseFlag>BrowseDirectChildren</BrowseFlag>
   <Filter>*</Filter>
   <StartingIndex>0</StartingIndex>
   <RequestedCount>200</RequestedCount>
   <SortCriteria></SortCriteria>
   <pana:X_FromCP>LumixLink2.0</pana:X_FromCP>
  </u:Browse>
 </s:Body>
</s:Envelope>"""
    try:
        resp = requests.post(
            f"http://{HOST}:60606/Server0/CDS_control",
            data=body,
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"',
                "User-Agent": "Panasonic Android/1 DM-CP",
            },
            timeout=30,
        )
        root = ET.fromstring(resp.text)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("browse_failed error=%s", exc)
        return -1
    for elem in root.iter():
        if "TotalMatches" in elem.tag and elem.text:
            return int(elem.text)
    return -1


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_scpd()
