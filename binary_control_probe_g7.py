"""Control probes for the DMC-G7 binary file server (no capture, no download).

Checks whether the port-50001 binary server serves known files at all
(control file DO1000198.JPG), with and without directory prefixes, and
re-browses the UPnP ContentDirectory to see whether the list refreshed
after gallery access on the camera.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET

import requests

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_binary_control.log"
LOGGER = logging.getLogger(__name__)

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"
SOAP_URL = f"http://{HOST}:60606/Server0/CDS_control"
SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
    "SOAPAction": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"',
    "User-Agent": "Panasonic Android/1 DM-CP",
}

CONTROL_NAMES = [
    "DO1000198.JPG",
    "DO1000183.MP4",
    "DCIM/100_PANA/DO1000198.JPG",
    "100_PANA/DO1000198.JPG",
    "DCIM/DO1000198.JPG",
    "/DO1000198.JPG",
]


def _probe(name: str, use_ua: bool = False) -> None:
    url = f"{BINARY_BASE}/{name.lstrip('/')}"
    headers = {"User-Agent": "Panasonic Android/1 DM-CP"} if use_ua else {}
    try:
        with requests.get(url, stream=True, timeout=10, headers=headers) as resp:
            LOGGER.info(
                "binary_probe name=%s ua=%s status=%s type=%s size=%s",
                name,
                use_ua,
                resp.status_code,
                resp.headers.get("Content-Type"),
                resp.headers.get("Content-Length"),
            )
    except Exception as exc:  # noqa: BLE001 - logged, not fatal
        LOGGER.info("binary_probe name=%s ua=%s error=%s", name, use_ua, exc)


def _browse_count() -> int:
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" xmlns:pana="urn:schemas-panasonic-com:pana">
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
        resp = requests.post(SOAP_URL, data=body, headers=SOAP_HEADERS, timeout=30)
        root = ET.fromstring(resp.text)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("browse_failed error=%s", exc)
        return 0
    count = 0
    for elem in root.iter():
        if "TotalMatches" in elem.tag and elem.text:
            count = int(elem.text)
    return count


def probe_binary_control() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)
        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        LOGGER.info("camcmd playmode ok")
        time.sleep(1.5)

        LOGGER.info("cds_browse_total_after_gallery=%s", _browse_count())

        for name in CONTROL_NAMES:
            _probe(name)
        for name in ("DO1000198.JPG", "DO1000199.JPG", "DO1000199.RW2", "DO1000200.JPG", "DO1000200.RW2"):
            _probe(name, use_ua=True)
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
    probe_binary_control()
