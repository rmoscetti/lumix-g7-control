"""
Lumix G7 Vision — Camera media client

Implements the low-level media-access layer used to browse files exposed by
the Panasonic Lumix G7 and to download their binary resources. Camera media
are discovered through the UPnP ContentDirectory service, while downloads use
the resource URLs returned by the camera itself.

The module deliberately hides SOAP, DIDL-Lite, HTTP streaming, and temporary
file handling from the higher-level camera API.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests

from .errors import (
    LumixConnectionError,
    LumixNotConnectedError,
    LumixProtocolError,
    LumixTimeoutError,
)
from .models import CameraMediaItem, CameraResource, MediaDownloadResult

LOGGER = logging.getLogger(__name__)

# The ContentDirectory may contain more items than the camera returns in one
# response. A fixed page size therefore limits each request while ``list_all()``
# continues requesting subsequent pages until enumeration is complete.
BROWSE_PAGE_SIZE = 50

# This User-Agent matches the LumixLink 2.0 reference client used when the
# tested G7 protocol behavior was characterized.
CONTENT_USER_AGENT = "Panasonic Android/1 DM-CP"

CONTENT_DIRECTORY_SERVICE = "urn:schemas-upnp-org:service:ContentDirectory:1"
SOAP_ACTION_BROWSE = f'"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'


def _local_name(tag: str) -> str:
    """Return an XML element name without its optional namespace prefix.

    ``ElementTree`` represents namespaced tags as ``{namespace}name``. Media
    responses use several XML namespaces, so comparing only the local name
    keeps the parsing code independent of the namespace URI.
    """
    return tag.rsplit("}", 1)[-1]


@dataclass(frozen=True)
class _BrowsePage:
    """Normalized representation of one ContentDirectory Browse response."""

    items: tuple[CameraMediaItem, ...]
    number_returned: int | None
    total_matches: int | None
    update_id: str | None
    raw_response: str


def _parse_browse_page(
    operation: str, raw_response: str
) -> _BrowsePage:
    """Parse one SOAP Browse response into camera media objects.

    UPnP wraps the actual media catalogue in two XML layers: a SOAP envelope
    contains a DIDL-Lite document describing media items and their resources.
    Keeping that protocol-specific parsing here lets the rest of the package
    work with ``CameraMediaItem`` and ``CameraResource`` objects instead.
    """
    try:
        envelope = ET.fromstring(raw_response)
    except ET.ParseError as exc:
        raise LumixProtocolError(
            operation,
            "Invalid ContentDirectory response",
            raw_response=raw_response,
            cause=exc,
        ) from exc

    fault_code: str | None = None
    didl_xml: str | None = None
    number_returned: int | None = None
    total_matches: int | None = None
    update_id: str | None = None
    for node in envelope.iter():
        name = _local_name(node.tag)
        if name == "errorCode" and node.text:
            fault_code = (node.text or "").strip()
        elif name == "Result" and node.text:
            didl_xml = node.text
        elif name == "NumberReturned" and node.text:
            try:
                number_returned = int(node.text.strip())
            except ValueError:
                number_returned = None
        elif name == "TotalMatches" and node.text:
            try:
                total_matches = int(node.text.strip())
            except ValueError:
                total_matches = None
        elif name == "UpdateID" and node.text:
            update_id = (node.text or "").strip()

    if fault_code is not None:
        raise LumixProtocolError(
            operation,
            f"ContentDirectory refused the Browse: UPnPError {fault_code}. "
            "On the tested DMC-G7 (firmware D2.80) the ContentDirectory "
            "Browse used for media discovery succeeded in playmode; the "
            "same Browse in recmode returned UPnPError 701 'No such "
            "object'. Use media_mode() before listing media.",
            raw_response=raw_response,
        )

    if didl_xml is None:
        raise LumixProtocolError(
            operation,
            "ContentDirectory response has no Result element",
            raw_response=raw_response,
        )

    try:
        didl = ET.fromstring(didl_xml)
    except ET.ParseError as exc:
        raise LumixProtocolError(
            operation,
            "Invalid DIDL-Lite payload in ContentDirectory response",
            raw_response=raw_response,
            cause=exc,
        ) from exc

    items = []
    for node in didl.iter():
        name = _local_name(node.tag)
        if name not in ("item", "container"):
            continue
        title: str | None = None
        upnp_class: str | None = None
        resources = []
        for child in node:
            cname = _local_name(child.tag)
            if cname == "title":
                title = (child.text or "").strip() or None
            elif cname == "class":
                upnp_class = (child.text or "").strip() or None
            elif cname == "res":
                uri = (child.text or "").strip()
                attributes = {
                    (child_key.rsplit("}", 1)[-1]): value
                    for child_key, value in child.attrib.items()
                }
                protocol_info = attributes.pop("protocolInfo", "")
                if uri:
                    resources.append(
                        CameraResource.from_values(
                            uri, protocol_info, attributes
                        )
                    )
        items.append(
            CameraMediaItem.from_values(
                node.get("id"),
                node.get("parentID"),
                title,
                name,
                upnp_class,
                tuple(resources),
            )
        )
    return _BrowsePage(
        tuple(items),
        number_returned,
        total_matches,
        update_id,
        raw_response,
    )


def _browse_body(
    object_id: str, start: int, count: int, sort_criteria: str
) -> str:
    """Build the SOAP request body used to browse the ContentDirectory."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" xmlns:pana="urn:schemas-panasonic-com:pana">
   <ObjectID>{object_id}</ObjectID>
   <BrowseFlag>BrowseDirectChildren</BrowseFlag>
   <Filter>*</Filter>
   <StartingIndex>{start}</StartingIndex>
   <RequestedCount>{count}</RequestedCount>
   <SortCriteria>{sort_criteria}</SortCriteria>
   <pana:X_FromCP>LumixLink2.0</pana:X_FromCP>
  </u:Browse>
 </s:Body>
</s:Envelope>"""


class _MediaHttpClient:
    """Provide serialized access to the camera media services.

    The G7 exposes its media catalogue through a UPnP ContentDirectory service
    and serves the corresponding image files as ordinary HTTP resources. One
    reusable ``requests.Session`` is shared by both operations.

    Access to that session is serialized with a re-entrant lock. This prevents
    Browse requests, downloads, and ``close()`` from interfering with one
    another while a network operation is in progress.
    """

    def __init__(
        self,
        host: str,
        timeout: float,
        session_factory: Callable[[], requests.Session],
    ) -> None:
        self.host = host
        self.timeout = timeout
        self._session_factory = session_factory
        self._soap_url = f"http://{host}:60606/Server0/CDS_control"
        self._session: requests.Session | None = None
        # One lock protects the shared HTTP session across browsing, downloads,
        # opening, and closing. ``RLock`` also permits safe re-entry by the same
        # thread if lifecycle code later needs to nest protected operations.
        self._request_lock = threading.RLock()

    def open(self) -> None:
        """Open the reusable HTTP session if it is not already active."""
        with self._request_lock:
            if self._session is None:
                session = self._session_factory()
                # Camera traffic stays on the local network. Disabling environment
                # proxy settings prevents ``requests`` from routing it elsewhere.
                session.trust_env = False
                self._session = session

    def close(self) -> None:
        """Close the active HTTP session and return to a disconnected state."""
        with self._request_lock:
            session, self._session = self._session, None
            if session is not None:
                session.close()

    def browse(self, operation: str, *, object_id: str, start: int, count: int) -> _BrowsePage:
        """Request one page from the camera ContentDirectory."""
        body = _browse_body(object_id, start, count, "")
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": SOAP_ACTION_BROWSE,
            "User-Agent": CONTENT_USER_AGENT,
        }
        with self._request_lock:
            session = self._session
            if session is None:
                raise LumixNotConnectedError(
                    "The media HTTP session is not open; "
                    "call connect() or open() first"
                )
            started = time.monotonic()
            LOGGER.debug(
                "content_browse operation=%s url=%s start=%d count=%d",
                operation,
                self._soap_url,
                start,
                count,
            )
            try:
                response = session.post(
                    self._soap_url, data=body, headers=headers, timeout=self.timeout
                )
            except requests.Timeout as exc:
                duration = time.monotonic() - started
                raise LumixTimeoutError(
                    operation,
                    f"{operation} timed out after {duration:.3f}s",
                    url=self._soap_url,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc
            except requests.RequestException as exc:
                duration = time.monotonic() - started
                raise LumixConnectionError(
                    operation,
                    f"{operation} failed: {type(exc).__name__}: {exc}",
                    url=self._soap_url,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc
            duration = time.monotonic() - started
            raw_response = response.text
            LOGGER.debug(
                "content_browse_response operation=%s http_status=%d "
                "duration=%.3fs",
                operation,
                response.status_code,
                duration,
            )
            if not response.ok:
                raise LumixConnectionError(
                    operation,
                    f"HTTP {response.status_code} for {operation}",
                    url=response.url or self._soap_url,
                    duration_seconds=duration,
                    http_status=response.status_code,
                    raw_response=raw_response,
                )
            return _parse_browse_page(operation, raw_response)

    def list_all(
        self, operation: str, *, object_id: str = "0"
    ) -> tuple[CameraMediaItem, ...]:
        """Enumerate all media items by following ContentDirectory pages.

        UPnP Browse supports pagination through ``StartingIndex`` and
        ``RequestedCount``. Enumeration stops when the returned page is short,
        when ``TotalMatches`` confirms completion, or when the camera repeats a
        page that has already been seen. The repeated-page guard prevents an
        uncooperative server from creating an infinite loop.
        """
        items: list[CameraMediaItem] = []
        seen_ids: set[str] = set()
        start = 0
        while True:
            page = self.browse(
                operation, object_id=object_id, start=start, count=BROWSE_PAGE_SIZE
            )
            returned = page.number_returned
            page_ids = {
                item.item_id
                for item in page.items
                if item.item_id is not None
            }
            if page_ids and page_ids.issubset(seen_ids):
                # A page we already collected: the server is ignoring
                # StartingIndex. Stop before appending it a second time.
                break
            items.extend(page.items)
            seen_ids.update(page_ids)
            if returned is None or returned < BROWSE_PAGE_SIZE:
                break
            total_matches = page.total_matches
            if total_matches is not None and len(items) >= total_matches:
                break
            start += BROWSE_PAGE_SIZE
        return tuple(items)

    def download(
        self,
        operation: str,
        *,
        uri: str,
        destination: str | os.PathLike[str],
    ) -> MediaDownloadResult:
        """Download one camera resource without exposing a partial final file.

        The URI is accepted only when it targets the configured camera host;
        redirects are deliberately disabled so a download cannot silently move
        to another server. The response body is streamed in chunks, which avoids
        loading a potentially large RAW file entirely into memory.

        Data is first written to a temporary sibling file. ``os.replace()`` then
        promotes that file to the requested destination only after the transfer
        succeeds, so callers never mistake an incomplete download for a finished
        image. The request lock also prevents browsing or ``close()`` from using
        the shared session while the transfer is active.
        """
        parsed = urlsplit(uri)
        if parsed.scheme != "http" or (parsed.hostname or "").lower() != self.host.lower():
            raise LumixProtocolError(
                operation,
                f"resource URI must target the camera host {self.host}",
                raw_response=uri,
            )

        destination_path = Path(destination)
        partial = destination_path.with_name(
            f".{destination_path.name}.lumix.part"
        )

        started = time.monotonic()

        def cleanup_partial() -> None:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass

        with self._request_lock:
            session = self._session
            if session is None:
                raise LumixNotConnectedError(
                    "The media HTTP session is not open; "
                    "call connect() or open() first"
                )
            try:
                with session.get(
                    uri,
                    stream=True,
                    timeout=self.timeout,
                    allow_redirects=False,
                ) as response:
                    status = response.status_code
                    if not (200 <= status < 300):
                        raise LumixConnectionError(
                            operation,
                            f"HTTP {status} for {operation}",
                            url=uri,
                            http_status=status,
                            raw_response=None,
                        )
                    content_length_header = response.headers.get("Content-Length")
                    try:
                        content_length = (
                            None
                            if content_length_header is None
                            else int(content_length_header)
                        )
                    except ValueError:
                        content_length = None
                    transferred = 0
                    with partial.open("wb") as handle:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                handle.write(chunk)
                                transferred += len(chunk)
            except requests.Timeout as exc:
                cleanup_partial()
                duration = time.monotonic() - started
                raise LumixTimeoutError(
                    operation,
                    f"{operation} timed out after {duration:.3f}s",
                    url=uri,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc
            except requests.RequestException as exc:
                cleanup_partial()
                duration = time.monotonic() - started
                raise LumixConnectionError(
                    operation,
                    f"{operation} failed: {type(exc).__name__}: {exc}",
                    url=uri,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc
            except BaseException:
                cleanup_partial()
                raise

            try:
                os.replace(partial, destination_path)
            except OSError:
                cleanup_partial()
                raise
            return MediaDownloadResult(
                uri=uri,
                destination=str(destination_path),
                bytes_transferred=transferred,
                http_status=status,
                content_length=content_length,
                duration_seconds=time.monotonic() - started,
                received_at=datetime.now(timezone.utc),
            )
