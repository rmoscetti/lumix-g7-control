"""
Lumix G7 Vision — Camera media tests

Exercises the media-access path without contacting real hardware. The tests
cover UPnP ContentDirectory parsing, pagination, playmode transitions, media
discovery, streamed downloads, session lifecycle, and recovery-oriented safety
rules using fully simulated HTTP responses.

Control-only behavior remains covered by ``test_camera_control.py``. This file
focuses on the separate media client and on workflows that depend on camera
media identity rather than on filename or listing-order assumptions.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import io
import threading
import time
import unittest
import xml.sax.saxutils
from pathlib import Path

import requests
import urllib3
from urllib3.exceptions import ProtocolError as Urllib3ProtocolError

from lumix_g7 import (
    CameraMediaItem,
    CameraResource,
    ConnectionState,
    LumixCamera,
    LumixCameraError,
    LumixCaptureUncertainError,
    LumixConnectionError,
    LumixDiscoveryTimeoutError,
    LumixNotConnectedError,
    LumixProtocolError,
    LumixTimeoutError,
    MediaDownloadResult,
)
from lumix_g7._media_client import _MediaHttpClient

OK_XML = '<?xml version="1.0"?><camrply><result>ok</result></camrply>'
STATE_XML = (
    '<?xml version="1.0"?><camrply><result>ok</result><state>'
    '<cammode>rec</cammode><batt>2/3</batt><sd_access>off</sd_access>'
    '</state></camrply>'
)
CAM_CGI = "http://camera/cam.cgi"
SOAP_URL = "http://camera:60606/Server0/CDS_control"


def make_response(body: str, *, status: int = 200) -> requests.Response:
    """Build a minimal non-streaming HTTP response for CGI and SOAP tests."""
    response = requests.Response()
    response.status_code = status
    response.url = CAM_CGI
    response.encoding = "utf-8"
    response._content = body.encode()
    return response


def make_stream_response(
    body: bytes, *, status: int = 200, headers: dict[str, str] | None = None
) -> requests.Response:
    """Build a streaming response that behaves like a camera media download."""
    response = requests.Response()
    response.status_code = status
    response.url = "http://camera:50001/"
    response.raw = urllib3.HTTPResponse(
        body=io.BytesIO(body),
        status=status,
        headers=dict(headers or {}),
        preload_content=False,
    )
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


def res_xml(
    pn: str,
    mime: str,
    prefix: str,
    item_id: str,
    ext: str = "JPG",
    extra: str = "",
) -> str:
    return (
        f'<res protocolInfo="http-get:*:{mime}:DLNA.ORG_OP=01;'
        f'PANASONIC.COM_PN={pn}"{extra}>'
        f"http://camera:50001/{prefix}{item_id}.{ext}</res>"
    )


def item_xml(
    item_id: str,
    title: str,
    cls: str,
    *,
    parent: str = "0",
    kind: str = "item",
    res: str = "",
) -> str:
    return (
        f'<{kind} id="{item_id}" parentID="{parent}" restricted="0">'
        f"<dc:title>{title}</dc:title>"
        f'<upnp:class name="{cls}">object.item.{cls}</upnp:class>{res}'
        f"</{kind}>"
    )


def browse_response(
    items_xml: str,
    *,
    number_returned: int,
    total_matches: int,
    update_id: str = "1",
) -> requests.Response:
    didl = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        f"{items_xml}</DIDL-Lite>"
    )
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body><u:BrowseResponse "
        'xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
        f"<Result>{xml.sax.saxutils.escape(didl)}</Result>"
        f"<NumberReturned>{number_returned}</NumberReturned>"
        f"<TotalMatches>{total_matches}</TotalMatches>"
        f"<UpdateID>{update_id}</UpdateID>"
        "</u:BrowseResponse></s:Body></s:Envelope>"
    )
    return make_response(body)


def fault_response(error_code: str = "701") -> requests.Response:
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        "<s:Body><s:Fault><faultcode>s:Client</faultcode>"
        "<faultstring>UPnPError</faultstring><detail>"
        '<UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
        f"<errorCode>{error_code}</errorCode>"
        "<errorDescription>No such object</errorDescription>"
        "</UPnPError></detail></s:Fault></s:Body></s:Envelope>"
    )
    return make_response(body)


class MediaFakeSession:
    """Thread-safe ``requests.Session`` stand-in for the complete media path.

    The same fake can represent CGI calls, SOAP ContentDirectory requests, and
    streamed resource downloads. Calls are recorded in a common structure so
    tests can assert both protocol contents and ordering.
    """

    def __init__(
        self,
        responses: list[requests.Response | BaseException] | None = None,
        fallback: requests.Response | BaseException | None = None,
    ) -> None:
        self.trust_env = True
        self.responses = list(responses or [])
        self.fallback = fallback
        self.calls: list[
            tuple[str, str, dict[str, str], str | None, bool, bool]
        ] = []
        self.sent_prepared: list[object] = []
        self._lock = threading.Lock()
        self.closed = False
        self.close_count = 0

    def _next(self) -> requests.Response | BaseException:
        if self.responses:
            return self.responses.pop(0)
        return self.fallback

    def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        timeout: float,
        stream: bool = False,
        allow_redirects: bool = True,
    ) -> requests.Response:
        del timeout
        with self._lock:
            self.calls.append(
                ("GET", url, dict(params or {}), None, stream, allow_redirects)
            )
            outcome = self._next()
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            raise AssertionError(f"No fake response for GET {url} {params}")
        return outcome

    def post(
        self,
        url: str,
        *,
        data: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float,
        stream: bool = False,
    ) -> requests.Response:
        del timeout
        with self._lock:
            self.calls.append(("POST", url, {}, data, stream, True))
            outcome = self._next()
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            raise AssertionError(f"No fake response for POST {url}")
        return outcome

    def send(
        self,
        prepared: object,
        *,
        timeout: float,
        stream: bool = False,
    ) -> requests.Response:
        del timeout
        with self._lock:
            self.sent_prepared.append(prepared)
            self.calls.append(
                ("POST", prepared.url, {}, prepared.body, stream, True)
            )
            outcome = self._next()
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            raise AssertionError(f"No fake response for POST {prepared.url}")
        return outcome

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


def camera_with_factory(
    factory: object,
    *,
    keepalive_interval: float = 60.0,
    keepalive_retries: int = 2,
    keepalive_retry_delay: float = 0.01,
    read_retries: int = 2,
    read_retry_delay: float = 0,
) -> LumixCamera:
    return LumixCamera(
        "camera",
        timeout=0.2,
        access_delay=0,
        keepalive_interval=keepalive_interval,
        keepalive_retries=keepalive_retries,
        keepalive_retry_delay=keepalive_retry_delay,
        read_retries=read_retries,
        read_retry_delay=read_retry_delay,
        _session_factory=factory,  # type: ignore[arg-type]
    )


def camera_for(
    session: MediaFakeSession,
    **kwargs: object,
) -> LumixCamera:
    return camera_with_factory(lambda: session, **kwargs)


class SessionFactory:
    """Provide fresh fake sessions in the order clients request them.

    Recording created sessions makes it possible to verify that reconnecting a
    camera replaces stale control and media sessions instead of reusing them.
    """

    def __init__(self, sessions: list[MediaFakeSession]) -> None:
        self._sessions = list(sessions)
        self.created: list[MediaFakeSession] = []

    def __call__(self) -> MediaFakeSession:
        session = self._sessions.pop(0)
        self.created.append(session)
        return session


def connected_session(
    extra: list[requests.Response | BaseException] | None = None,
) -> MediaFakeSession:
    responses = [
        make_response("ok,G7-3D8027,remote,encrypted"),
        make_response(OK_XML),
        make_response(STATE_XML),
    ]
    responses.extend(extra or [])
    return MediaFakeSession(
        responses=responses, fallback=make_response(STATE_XML)
    )


def cgi_calls(
    calls: list[tuple[str, str, dict[str, str], str | None, bool, bool]],
) -> list[dict[str, str]]:
    return [
        params
        for method, url, params, _, _, _ in calls
        if method == "GET" and url == CAM_CGI
    ]


def soap_calls(
    calls: list[tuple[str, str, dict[str, str], str | None, bool, bool]],
) -> list[str]:
    return [
        data or ""
        for method, url, _, data, _, _ in calls
        if method == "POST" and url == SOAP_URL
    ]


def wait_until(predicate, timeout: float = 1.0) -> bool:
    """Poll a background-condition efficiently until success or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class ContentParsingTests(unittest.TestCase):
    """Validate conversion of ContentDirectory XML into stable media models."""

    def test_browse_parses_items_containers_and_multiple_res(self) -> None:
        items_xml = (
            item_xml(
                "1030094",
                "103-0094",
                "imageItem",
                res=(
                    res_xml("CAM_ORG", "image/jpeg", "DO", "1030094")
                    + res_xml(
                        "CAM_TN",
                        "image/jpeg",
                        "DT",
                        "1030094",
                        extra=' size="3805"',
                    )
                ),
            )
            + item_xml(
                "1030095",
                "103-0095",
                "videoItem.movie",
                res=res_xml(
                    "CAM_AVC_MP4_HP_1080_50P_AAC",
                    "application/octet-stream",
                    "DO",
                    "1030095",
                    ext="MP4",
                ),
            )
            + item_xml("FOLDER", "100_PANA", "storageFolder", kind="container")
        )
        session = connected_session(
            [make_response(OK_XML), browse_response(items_xml, number_returned=3, total_matches=3)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual(len(items), 3)
        photo, video, folder = items
        self.assertEqual(photo.item_id, "1030094")
        self.assertEqual(photo.parent_id, "0")
        self.assertEqual(photo.title, "103-0094")
        self.assertEqual(photo.kind, "item")
        self.assertEqual(photo.upnp_class, "object.item.imageItem")
        self.assertEqual(len(photo.resources), 2)
        original, thumbnail = photo.resources
        self.assertIsInstance(original, CameraResource)
        self.assertEqual(original.uri, "http://camera:50001/DO1030094.JPG")
        self.assertIsNone(original.size)
        self.assertIn("PANASONIC.COM_PN=CAM_ORG", original.protocol_info)
        self.assertEqual(thumbnail.size, 3805)
        self.assertEqual(thumbnail.uri, "http://camera:50001/DT1030094.JPG")
        self.assertEqual(video.resources[0].uri, "http://camera:50001/DO1030095.MP4")
        self.assertEqual(folder.kind, "container")
        self.assertEqual(folder.item_id, "FOLDER")
        self.assertEqual(folder.upnp_class, "object.item.storageFolder")

    def test_browse_keeps_items_without_id_and_unknown_res_attributes(self) -> None:
        items_xml = (
            item_xml(
                "1000001",
                "100-0001",
                "imageItem",
                res=res_xml(
                    "CAM_ORG",
                    "image/jpeg",
                    "DO",
                    "1000001",
                    extra=' duration="0:00:10" unknown_attr="x"',
                ),
            )
            + '<item parentID="0" restricted="0"><dc:title>no-id</dc:title></item>'
        )
        session = connected_session(
            [make_response(OK_XML), browse_response(items_xml, number_returned=2, total_matches=2)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual(items[0].resources[0].attributes["duration"], "0:00:10")
        self.assertEqual(items[0].resources[0].attributes["unknown_attr"], "x")
        self.assertNotIn("protocolInfo", items[0].resources[0].attributes)
        self.assertIsNone(items[1].item_id)
        self.assertEqual(items[1].title, "no-id")
        self.assertEqual(items[1].resources, ())

    def test_select_original_uses_only_listed_resources(self) -> None:
        def item_with(*pairs: tuple[str, str, str, str]) -> CameraMediaItem:
            resources = tuple(
                CameraResource.from_values(
                    f"http://camera:50001/{prefix}7.{ext}",
                    f"http-get:*:{mime}:PANASONIC.COM_PN={pn}",
                    {},
                )
                for pn, mime, prefix, ext in pairs
            )
            return CameraMediaItem.from_values(
                "7", "0", "100-0007", "item", "object.item.imageItem", resources
            )

        with_org = item_with(("CAM_TN", "image/jpeg", "DT", "JPG"), ("CAM_ORG", "image/jpeg", "DO", "JPG"))
        self.assertEqual(with_org.select_original().uri, "http://camera:50001/DO7.JPG")

        with_raw = item_with(("CAM_TN", "image/jpeg", "DT", "JPG"), ("CAM_RAW", "image/jpeg", "DO", "RW2"))
        self.assertEqual(with_raw.select_original().uri, "http://camera:50001/DO7.RW2")

        with_video = item_with(("CAM_TN", "image/jpeg", "DT", "JPG"), ("CAM_AVC_MP4_HP_1080_50P_AAC", "application/octet-stream", "DO", "MP4"))
        self.assertEqual(with_video.select_original().uri, "http://camera:50001/DO7.MP4")

        with_only_tn = item_with(("CAM_TN", "image/jpeg", "DT", "JPG"))
        self.assertEqual(with_only_tn.select_original().uri, "http://camera:50001/DT7.JPG")

        empty = CameraMediaItem.from_values("8", "0", None, "item", None, ())
        self.assertIsNone(empty.select_original())

    def test_browse_fault_in_recmode_raises_protocol_error(self) -> None:
        session = connected_session(
            [make_response(OK_XML), fault_response("701")]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            with self.assertRaises(LumixProtocolError) as raised:
                camera.get_media_list()

        self.assertIn("701", str(raised.exception))
        self.assertIn("No such object", str(raised.exception))

    def test_browse_invalid_xml_raises_protocol_error(self) -> None:
        session = connected_session(
            [make_response(OK_XML), make_response("not xml")]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            with self.assertRaises(LumixProtocolError):
                camera.get_media_list()

    def test_browse_missing_result_raises_protocol_error(self) -> None:
        body = (
            '<?xml version="1.0"?><s:Envelope><s:Body><u:BrowseResponse>'
            "<NumberReturned>0</NumberReturned></u:BrowseResponse>"
            "</s:Body></s:Envelope>"
        )
        session = connected_session(
            [make_response(OK_XML), make_response(body)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            with self.assertRaises(LumixProtocolError):
                camera.get_media_list()


class PaginationTests(unittest.TestCase):
    """Verify complete media enumeration across imperfect paginated listings.

    Pagination must terminate safely even when the camera omits counters or
    repeats a page, and must never depend on media ordering.
    """

    def test_list_media_paginates_until_last_partial_page(self) -> None:
        first_page = "".join(
            item_xml(str(i), f"100-{i:04d}", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", str(i)))
            for i in range(1000001, 1000051)
        )
        second_page = "".join(
            item_xml(str(i), f"100-{i:04d}", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", str(i)))
            for i in range(1000051, 1000053)
        )
        session = connected_session(
            [
                make_response(OK_XML),
                browse_response(first_page, number_returned=50, total_matches=52),
                browse_response(second_page, number_returned=2, total_matches=52),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual(len(items), 52)
        self.assertEqual(items[0].item_id, "1000001")
        self.assertEqual(items[-1].item_id, "1000052")
        bodies = soap_calls(session.calls)
        self.assertEqual(len(bodies), 2)
        self.assertIn("<StartingIndex>0</StartingIndex>", bodies[0])
        self.assertIn("<StartingIndex>50</StartingIndex>", bodies[1])

    def test_list_media_stops_when_server_repeats_a_page(self) -> None:
        repeated = item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001"))
        session = connected_session(
            [
                make_response(OK_XML),
                browse_response(repeated, number_returned=50, total_matches=50),
                browse_response(repeated, number_returned=50, total_matches=50),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual([i.item_id for i in items], ["1000001"])
        self.assertEqual(len(soap_calls(session.calls)), 2)

    def test_list_media_stops_on_total_matches(self) -> None:
        full_page = "".join(
            item_xml(str(i), f"100-{i:04d}", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", str(i)))
            for i in range(1000001, 1000051)
        )
        session = connected_session(
            [
                make_response(OK_XML),
                browse_response(full_page, number_returned=50, total_matches=50),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual(len(items), 50)
        self.assertEqual(len(soap_calls(session.calls)), 1)

    def test_list_media_terminates_without_number_returned(self) -> None:
        page = item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001"))
        didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f"{page}</DIDL-Lite>"
        )
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            "<s:Body><u:BrowseResponse "
            'xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
            f"<Result>{xml.sax.saxutils.escape(didl)}</Result>"
            "</u:BrowseResponse></s:Body></s:Envelope>"
        )
        session = connected_session(
            [
                make_response(OK_XML),
                make_response(body),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual([i.item_id for i in items], ["1000001"])
        self.assertEqual(len(soap_calls(session.calls)), 1)

    def test_list_media_empty_listing(self) -> None:
        session = connected_session(
            [make_response(OK_XML), browse_response("", number_returned=0, total_matches=0)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual(items, ())

    def test_list_media_retries_transient_connection_error(self) -> None:
        page = item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001"))
        session = connected_session(
            [
                make_response(OK_XML),
                requests.Timeout("temporary"),
                browse_response(page, number_returned=1, total_matches=1),
            ]
        )
        camera = camera_for(session, read_retries=1)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            items = camera.get_media_list()

        self.assertEqual([i.item_id for i in items], ["1000001"])


class MediaModeTests(unittest.TestCase):
    """Verify the temporary playmode boundary required for media access.

    Media operations must suspend keepalive traffic while playmode is active and
    attempt to restore recording mode on every exit path, including failures.
    """

    def test_media_mode_enters_playmode_and_restores_recmode(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                browse_response(item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001")), number_returned=1, total_matches=1),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            camera.get_media_list()

        params = cgi_calls(session.calls)
        self.assertEqual(
            params,
            [
                {"mode": "camcmd", "value": "playmode"},
                {"mode": "camcmd", "value": "recmode"},
            ],
        )

    def test_media_mode_restores_recmode_after_body_exception(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                browse_response(item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001")), number_returned=1, total_matches=1),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(RuntimeError):
            with camera.media_mode():
                camera.get_media_list()
                raise RuntimeError("boom")

        params = cgi_calls(session.calls)
        self.assertEqual(params[0], {"mode": "camcmd", "value": "playmode"})
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})

    def test_media_mode_restores_recmode_after_soap_error(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                fault_response("701"),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixProtocolError):
            with camera.media_mode():
                camera.get_media_list()

        params = cgi_calls(session.calls)
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})

    def test_media_mode_enter_failure_attempts_restore_and_reraise(self) -> None:
        session = connected_session(
            [
                make_response('<camrply><result>err_busy</result></camrply>'),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixCameraError):
            with camera.media_mode():
                self.fail("body must not run when entering fails")

        params = cgi_calls(session.calls)
        self.assertEqual(
            params,
            [
                {"mode": "camcmd", "value": "playmode"},
                {"mode": "camcmd", "value": "recmode"},
            ],
        )

    def test_media_mode_exit_failure_does_not_mask_body_error(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                make_response('<camrply><result>err_busy</result></camrply>'),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(ValueError):
            with camera.media_mode():
                raise ValueError("body error")

        params = cgi_calls(session.calls)
        self.assertEqual(params[0], {"mode": "camcmd", "value": "playmode"})
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})

    def test_media_mode_requires_connection(self) -> None:
        camera = camera_for(connected_session())

        with self.assertRaises(LumixNotConnectedError):
            with camera.media_mode():
                self.fail("must not enter without connection")

    def test_keepalive_is_suspended_during_media_mode(self) -> None:
        page = item_xml("1000001", "100-0001", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001"))
        session = connected_session(
            [make_response(OK_XML), browse_response(page, number_returned=1, total_matches=1)]
        )
        camera = camera_for(session, keepalive_interval=0.02)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            camera.get_media_list()
            time.sleep(0.2)
            during = cgi_calls(session.calls)
            self.assertEqual(during, [{"mode": "camcmd", "value": "playmode"}])

        self.assertTrue(
            wait_until(
                lambda: any(
                    params == {"mode": "getstate"}
                    for params in cgi_calls(session.calls)
                )
            )
        )
        params = cgi_calls(session.calls)
        self.assertEqual(
            [p for p in params if p["mode"] == "camcmd"][-1],
            {"mode": "camcmd", "value": "recmode"},
        )
        self.assertTrue(camera.keepalive_active)
        self.assertIsNotNone(camera.last_heartbeat_at)


def single_browse_response() -> requests.Response:
    """Return one small successful ContentDirectory page for lifecycle tests."""
    return browse_response(
        item_xml(
            "1000001",
            "100-0001",
            "imageItem",
            res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000001"),
        ),
        number_returned=1,
        total_matches=1,
    )


class LifecycleTests(unittest.TestCase):
    """Verify ownership and replacement of separate control and media sessions."""

    def test_reconnect_same_camera_uses_new_media_session(self) -> None:
        browse = single_browse_response()
        transport1 = connected_session(
            [make_response(OK_XML), make_response(OK_XML)]
        )
        content1 = MediaFakeSession(responses=[browse])
        transport2 = connected_session(
            [make_response(OK_XML), make_response(OK_XML)]
        )
        content2 = MediaFakeSession(responses=[browse])
        factory = SessionFactory(
            [transport1, content1, transport2, content2]
        )
        camera = camera_with_factory(factory)
        self.addCleanup(camera.close)

        camera.connect()
        with camera.media_mode():
            first = camera.get_media_list()
        camera.close()
        self.assertTrue(transport1.closed)
        self.assertTrue(content1.closed)

        camera.connect()
        with camera.media_mode():
            second = camera.get_media_list()
        camera.close()

        self.assertEqual([i.item_id for i in first], ["1000001"])
        self.assertEqual([i.item_id for i in second], ["1000001"])
        self.assertEqual(
            factory.created, [transport1, content1, transport2, content2]
        )
        self.assertEqual(len(soap_calls(content1.calls)), 1)
        self.assertEqual(len(soap_calls(content2.calls)), 1)
        self.assertTrue(transport2.closed)
        self.assertTrue(content2.closed)

    def test_reconnect_from_connection_lost_without_close(self) -> None:
        browse = single_browse_response()
        transport1 = connected_session(
            [make_response(OK_XML), make_response(OK_XML)]
        )
        content1 = MediaFakeSession(responses=[browse])
        transport2 = connected_session(
            [make_response(OK_XML), make_response(OK_XML)]
        )
        content2 = MediaFakeSession(responses=[browse])
        factory = SessionFactory(
            [transport1, content1, transport2, content2]
        )
        camera = camera_with_factory(factory)
        self.addCleanup(camera.close)

        camera.connect()
        with camera.media_mode():
            camera.get_media_list()

        # Reconnect from CONNECTION_LOST without an explicit close().
        camera._set_connection_state(ConnectionState.CONNECTION_LOST)

        camera.connect()
        with camera.media_mode():
            second = camera.get_media_list()

        self.assertEqual([i.item_id for i in second], ["1000001"])
        self.assertEqual(
            factory.created, [transport1, content1, transport2, content2]
        )
        # Both stale sessions must be replaced.
        self.assertTrue(transport1.closed)
        self.assertTrue(content1.closed)
        self.assertEqual(len(soap_calls(content1.calls)), 1)
        self.assertEqual(len(soap_calls(content2.calls)), 1)
        self.assertEqual(camera.connection_state, ConnectionState.CONNECTED)

    def test_connect_failure_closes_both_sessions(self) -> None:
        transport = MediaFakeSession(responses=[requests.Timeout("no camera")])
        content = MediaFakeSession()
        factory = SessionFactory([transport, content])
        camera = camera_with_factory(factory)

        with self.assertRaises(LumixTimeoutError):
            camera.connect()

        self.assertTrue(transport.closed)
        self.assertTrue(content.closed)
        self.assertEqual(transport.close_count, 1)
        self.assertEqual(content.close_count, 1)
        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)

    def test_connect_sets_trust_env_false_on_both_sessions(self) -> None:
        transport = connected_session()
        content = MediaFakeSession()
        factory = SessionFactory([transport, content])
        camera = camera_with_factory(factory)
        self.addCleanup(camera.close)
        camera.connect()

        self.assertFalse(transport.trust_env)
        self.assertFalse(content.trust_env)

    def test_media_http_client_open_close_idempotent(self) -> None:
        first = MediaFakeSession()
        second = MediaFakeSession()
        factory = SessionFactory([first, second])
        client = _MediaHttpClient("camera", 0.2, factory)

        client.open()
        client.open()
        self.assertEqual(factory.created, [first])

        client.close()
        client.close()
        self.assertEqual(first.close_count, 1)

        client.open()
        client.close()
        self.assertEqual(factory.created, [first, second])
        self.assertTrue(second.closed)

    def test_media_http_client_browse_and_download_after_close_raise(self) -> None:
        client = _MediaHttpClient("camera", 0.2, SessionFactory([]))

        with self.assertRaises(LumixNotConnectedError):
            client.browse("get_media_list", object_id="0", start=0, count=50)
        with self.assertRaises(LumixNotConnectedError):
            client.download(
                "download_media",
                uri="http://camera:50001/DO1.JPG",
                destination="out.bin",
            )


class RestoreSemanticsTests(unittest.TestCase):
    """Verify error precedence when restoring recording mode also fails.

    A cleanup failure should propagate only when the protected body succeeded;
    otherwise the original body error remains the primary failure.
    """

    def test_restore_error_propagates_when_body_succeeded(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                make_response('<camrply><result>err_busy</result></camrply>'),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixCameraError):
            with camera.media_mode():
                pass

        params = cgi_calls(session.calls)
        self.assertEqual(params[0], {"mode": "camcmd", "value": "playmode"})
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})

    def test_restore_error_preserves_body_error(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                make_response('<camrply><result>err_busy</result></camrply>'),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(ValueError) as raised:
            with camera.media_mode():
                raise ValueError("body error")

        self.assertEqual(str(raised.exception), "body error")
        params = cgi_calls(session.calls)
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})

    def test_restore_error_does_not_mask_soap_error(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                fault_response("701"),
                make_response('<camrply><result>err_busy</result></camrply>'),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixProtocolError) as raised:
            with camera.media_mode():
                camera.get_media_list()

        self.assertIn("701", str(raised.exception))
        params = cgi_calls(session.calls)
        self.assertEqual(params[-1], {"mode": "camcmd", "value": "recmode"})


BASELINE_IDS = (1000183, 1000184, 1000189)


def baseline_xml() -> str:
    return "".join(
        item_xml(str(item_id), f"100-{str(item_id)[-4:]}", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", str(item_id)))
        for item_id in BASELINE_IDS
    )


def new_item_xml(item_id: int, cls: str = "imageItem", ext: str = "JPG") -> str:
    pn = "CAM_AVC_MP4_HP_1080_50P_AAC" if cls != "imageItem" else "CAM_ORG"
    mime = "application/octet-stream" if cls != "imageItem" else "image/jpeg"
    return item_xml(str(item_id), f"100-{str(item_id)[-4:]}", cls, res=res_xml(pn, mime, "DO", str(item_id), ext=ext))


class DiscoveryTests(unittest.TestCase):
    """Verify media discovery from explicit camera item-identity differences.

    New media are identified by ``item_id`` relative to a captured baseline,
    never by filenames, numeric gaps, listing order, or ``UpdateID`` heuristics.
    Discovery itself performs no physical capture.
    """

    def make_session(self, *extra: requests.Response) -> MediaFakeSession:
        return connected_session([make_response(OK_XML), *extra])

    def test_discovers_new_item_via_item_id_diff(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual([i.item_id for i in new_items], ["1000190"])

    def test_discovers_multiple_new_items_at_once(self) -> None:
        post = baseline_xml() + new_item_xml(1000190) + new_item_xml(1000191, "videoItem.movie", "MP4")
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(post, number_returned=5, total_matches=5),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual(sorted(i.item_id for i in new_items), ["1000190", "1000191"])

    def test_diff_is_order_independent(self) -> None:
        post = (
            new_item_xml(1000190)
            + item_xml("1000189", "100-0189", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000189"))
            + item_xml("1000184", "100-0184", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000184"))
            + item_xml("1000183", "100-0183", "imageItem", res=res_xml("CAM_ORG", "image/jpeg", "DO", "1000183"))
        )
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(post, number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual([i.item_id for i in new_items], ["1000190"])

    def test_filename_numbering_gaps_do_not_break_discovery(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(baseline_xml() + new_item_xml(1000201), number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual([i.item_id for i in new_items], ["1000201"])

    def test_update_id_unchanged_is_not_used_as_change_signal(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3, update_id="1"),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4, update_id="1"),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual([i.item_id for i in new_items], ["1000190"])

    def test_discover_requires_explicit_baseline(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            with self.assertRaises(TypeError):
                camera.discover_new_media()
            with self.assertRaises(TypeError):
                camera.discover_new_media(None)
            session.responses.clear()

        self.assertEqual(soap_calls(session.calls), [])

    def test_baseline_accepts_plain_id_collection(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            camera.get_media_list()
            new_items = camera.discover_new_media(["1000183", "1000184", "1000189"])

        self.assertEqual([i.item_id for i in new_items], ["1000190"])

    def test_discovery_timeout_raises_dedicated_error(self) -> None:
        session = connected_session(
            [
                make_response(OK_XML),
                *[browse_response(baseline_xml(), number_returned=3, total_matches=3) for _ in range(10)],
                make_response(OK_XML),
                make_response(OK_XML),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            with self.assertRaises(LumixDiscoveryTimeoutError) as raised:
                camera.discover_new_media(
                    ["1000183", "1000184", "1000189"],
                    poll_interval=0.02,
                    discovery_timeout=0.15,
                )
            session.responses.clear()

        self.assertEqual(raised.exception.baseline_count, 3)
        self.assertGreaterEqual(raised.exception.polls, 2)
        self.assertEqual(camera.last_error.operation, "discover_new_media")

    def test_soap_fault_raises_immediately(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            fault_response("701"),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with camera.media_mode():
            baseline = camera.get_media_list()
            with self.assertRaises(LumixProtocolError) as raised:
                camera.discover_new_media(baseline, poll_interval=0.01)
            session.responses.clear()

        self.assertIn("701", str(raised.exception))
        self.assertIn("No such object", str(raised.exception))
        self.assertEqual(len(soap_calls(session.calls)), 2)

    def test_capture_is_not_performed_by_discovery(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            baseline = camera.get_media_list()
            new_items = camera.discover_new_media(baseline)

        self.assertEqual([i.item_id for i in new_items], ["1000190"])
        self.assertEqual(
            [p for p in cgi_calls(session.calls) if p["mode"] == "camcmd"],
            [
                {"mode": "camcmd", "value": "playmode"},
                {"mode": "camcmd", "value": "recmode"},
            ],
        )

    def test_workflow_sends_single_capture_and_no_retry(self) -> None:
        session = self.make_session(
            browse_response(baseline_xml(), number_returned=3, total_matches=3),
            make_response(OK_XML),
            make_response(OK_XML),
            make_response(OK_XML),
            browse_response(baseline_xml() + new_item_xml(1000190), number_returned=4, total_matches=4),
            make_response(OK_XML),
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with camera.media_mode():
            baseline = camera.get_media_list()
        capture_result = camera.capture()
        with camera.media_mode():
            new_items = camera.discover_new_media(baseline)

        self.assertEqual(capture_result.operation, "capture")
        self.assertEqual(len(new_items), 1)
        params = cgi_calls(session.calls)
        self.assertEqual(
            params,
            [
                {"mode": "camcmd", "value": "playmode"},
                {"mode": "camcmd", "value": "recmode"},
                {"mode": "camcmd", "value": "capture"},
                {"mode": "camcmd", "value": "playmode"},
                {"mode": "camcmd", "value": "recmode"},
            ],
        )

    def test_capture_uncertain_is_not_retried_by_discovery(self) -> None:
        session = connected_session(
            [
                requests.Timeout("ambiguous shutter"),
            ]
        )
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixCaptureUncertainError):
            camera.capture()

        self.assertEqual(
            session.calls.count(
                ("GET", CAM_CGI, {"mode": "camcmd", "value": "capture"}, None, False, True)
            ),
            1,
        )


class DownloadTests(unittest.TestCase):
    """Verify safe streaming of camera-provided resource URIs.

    The tests cover host validation, redirect rejection, partial-file cleanup,
    exact URI use, HTTP status preservation, and synchronization between an
    in-flight download and client shutdown.
    """

    def test_download_streams_uri_from_metadata_without_content_length(self) -> None:
        body = b"\xff\xd8\xff\xdb" + b"\x00" * 3801 + b"\xff\xd9" + b"\x00\x09"
        session = connected_session([make_stream_response(body)])
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()
        destination = Path(__file__).with_name("dl_test_out.bin")

        try:
            result = camera.download_media(
                "http://camera:50001/DO1030094.JPG", destination
            )

            self.assertIsInstance(result, MediaDownloadResult)
            self.assertEqual(result.bytes_transferred, len(body))
            self.assertEqual(result.http_status, 200)
            self.assertIsNone(result.content_length)
            self.assertEqual(result.destination, str(destination))
            self.assertEqual(destination.read_bytes(), body)
            self.assertEqual(
                session.calls[0][:2], ("GET", "http://camera:50001/DO1030094.JPG")
            )
            self.assertFalse(Path(f".{destination.name}.lumix.part").exists())
        finally:
            destination.unlink(missing_ok=True)

    def test_download_uses_exact_uri_even_if_it_mismatches_filename_patterns(self) -> None:
        body = b"payload"
        session = connected_session([make_stream_response(body)])
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()
        destination = Path(__file__).with_name("dl_test_uri.bin")

        try:
            camera.download_media("http://camera:50001/RAW-XYZ.JPG", destination)
            self.assertEqual(
                session.calls[0][1], "http://camera:50001/RAW-XYZ.JPG"
            )
            self.assertEqual(destination.read_bytes(), body)
        finally:
            destination.unlink(missing_ok=True)

    def test_download_reports_content_length_when_present(self) -> None:
        body = b"0123456789"
        session = connected_session(
            [make_stream_response(body, headers={"Content-Length": "10"})]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        destination = Path(__file__).with_name("dl_test_len.bin")

        try:
            result = camera.download_media("http://camera:50001/DO1.JPG", destination)
            self.assertEqual(result.content_length, 10)
            self.assertEqual(result.bytes_transferred, 10)
        finally:
            destination.unlink(missing_ok=True)

    def test_download_rejects_redirect(self) -> None:
        session = connected_session(
            [
                make_stream_response(
                    b"",
                    status=302,
                    headers={"Location": "http://evil.example/DO1.JPG"},
                )
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()
        destination = Path(__file__).with_name("dl_test_redirect.bin")

        try:
            with self.assertRaises(LumixConnectionError) as raised:
                camera.download_media(
                    "http://camera:50001/DO1.JPG", destination
                )

            # Redirects are rejected rather than followed to another host, while
            # preserving the camera's actual HTTP response status for diagnosis.
            self.assertEqual(raised.exception.http_status, 302)
            # The safety guarantee is enforced at request time, not only after
            # inspecting a redirected response.
            self.assertEqual(session.calls[0][-1], False)
            self.assertFalse(destination.exists())
            self.assertFalse(Path(f".{destination.name}.lumix.part").exists())
        finally:
            destination.unlink(missing_ok=True)

    def test_download_reports_real_status_for_non_200_2xx(self) -> None:
        # The client accepts the HTTP success class rather than assuming that
        # every valid camera transfer must return exactly status 200.
        body = b"accepted-partial"
        session = connected_session(
            [make_stream_response(body, status=206)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()
        destination = Path(__file__).with_name("dl_test_206.bin")

        try:
            result = camera.download_media(
                "http://camera:50001/DO1.JPG", destination
            )
            self.assertEqual(result.http_status, 206)
            self.assertEqual(result.bytes_transferred, len(body))
            self.assertEqual(destination.read_bytes(), body)
        finally:
            destination.unlink(missing_ok=True)

    def test_download_http_error_cleans_partial_and_raises(self) -> None:
        session = connected_session(
            [make_stream_response(b"", status=404)]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        destination = Path(__file__).with_name("dl_test_404.bin")

        with self.assertRaises(LumixConnectionError) as raised:
            camera.download_media("http://camera:50001/DO1.JPG", destination)

        self.assertEqual(raised.exception.http_status, 404)
        self.assertFalse(destination.exists())
        self.assertFalse(Path(f".{destination.name}.lumix.part").exists())
        self.assertEqual(camera.last_error.operation, "download_media")

    def test_download_interrupted_stream_removes_partial_file(self) -> None:
        class BrokenRaw:
            def stream(self, chunk_size: int, decode_content: bool = True):
                del chunk_size, decode_content
                yield b"partial-data-"
                raise Urllib3ProtocolError("connection reset")

            def close(self) -> None:
                return

        response = requests.Response()
        response.status_code = 200
        response.url = "http://camera:50001/"
        response.raw = BrokenRaw()
        session = connected_session([response])
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        destination = Path(__file__).with_name("dl_test_broken.bin")
        partial = Path(f".{destination.name}.lumix.part")

        with self.assertRaises(LumixConnectionError):
            camera.download_media("http://camera:50001/DO1.JPG", destination)

        self.assertFalse(destination.exists())
        self.assertFalse(partial.exists())

    def test_download_timeout_removes_partial_file(self) -> None:
        class TimeoutRaw:
            def stream(self, chunk_size: int, decode_content: bool = True):
                del chunk_size, decode_content
                yield b"partial-"
                raise urllib3.exceptions.ReadTimeoutError(None, None, "slow")

            def close(self) -> None:
                return

        response = requests.Response()
        response.status_code = 200
        response.url = "http://camera:50001/"
        response.raw = TimeoutRaw()
        session = connected_session([response])
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        destination = Path(__file__).with_name("dl_test_timeout.bin")
        partial = Path(f".{destination.name}.lumix.part")

        with self.assertRaises(LumixConnectionError):
            camera.download_media("http://camera:50001/DO1.JPG", destination)

        self.assertFalse(destination.exists())
        self.assertFalse(partial.exists())

    def test_download_rejects_uri_not_targeting_camera_host(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        with self.assertRaises(LumixProtocolError):
            camera.download_media("http://evil.example:50001/DO1.JPG", "out.bin")

        self.assertEqual(session.calls, [])

    def test_download_rejects_non_http_uri(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixProtocolError):
            camera.download_media("file:///etc/passwd", "out.bin")

    def test_download_rejects_empty_uri(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(ValueError):
            camera.download_media("", "out.bin")
        with self.assertRaises(ValueError):
            camera.download_media(123, "out.bin")

    def test_download_requires_connection(self) -> None:
        camera = camera_for(connected_session())

        with self.assertRaises(LumixNotConnectedError):
            camera.download_media("http://camera:50001/DO1.JPG", "out.bin")

    def test_download_overwrites_existing_destination_on_success(self) -> None:
        body = b"new-content"
        session = connected_session([make_stream_response(body)])
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        destination = Path(__file__).with_name("dl_test_overwrite.bin")
        destination.write_bytes(b"old-content")

        try:
            camera.download_media("http://camera:50001/DO1.JPG", destination)
            self.assertEqual(destination.read_bytes(), body)
        finally:
            destination.unlink(missing_ok=True)

    def test_close_waits_for_in_flight_download(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class BlockingRaw:
            def stream(self, chunk_size: int, decode_content: bool = True):
                del chunk_size, decode_content
                yield b"first-half-"
                # Hold the stream deliberately so the test can observe whether
                # ``close()`` waits for the media-client lock.
                started.set()
                if not release.wait(timeout=2.0):
                    raise AssertionError("test did not release the download")
                yield b"-second-half"

            def close(self) -> None:
                return

        response = requests.Response()
        response.status_code = 200
        response.url = "http://camera:50001/"
        response.raw = BlockingRaw()
        session = MediaFakeSession(responses=[response])
        factory = SessionFactory([session])
        client = _MediaHttpClient("camera", 0.2, factory)
        client.open()
        destination = Path(__file__).with_name("dl_test_serial.bin")
        result_holder: dict[str, object] = {}

        def run_download() -> None:
            result_holder["result"] = client.download(
                "download_media",
                uri="http://camera:50001/DO1.JPG",
                destination=destination,
            )

        about_to_close = threading.Event()
        closer_done = threading.Event()

        def run_close() -> None:
            about_to_close.set()
            client.close()
            closer_done.set()

        try:
            worker = threading.Thread(target=run_download)
            worker.start()
            self.assertTrue(started.wait(timeout=2.0))

            closer = threading.Thread(target=run_close)
            closer.start()
            self.assertTrue(about_to_close.wait(timeout=2.0))

            # Closing the client must not invalidate a session that an active
            # download is still using.
            self.assertFalse(session.closed)

            release.set()
            worker.join(timeout=2.0)
            closer.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            self.assertFalse(closer.is_alive())
            self.assertTrue(closer_done.is_set())

            result = result_holder["result"]
            self.assertIsInstance(result, MediaDownloadResult)
            self.assertEqual(result.bytes_transferred, 23)
            self.assertEqual(result.http_status, 200)
            # Once the transfer releases the shared lock, shutdown can safely
            # close the underlying HTTP session.
            self.assertTrue(session.closed)
        finally:
            release.set()
            destination.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
