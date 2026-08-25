"""
Lumix G7 Vision — Camera control client

Implements the low-level HTTP client used to communicate with the Panasonic
``cam.cgi`` endpoint. The module serializes requests to the camera, translates
network failures into package-specific exceptions, and normalizes Panasonic
responses before they reach the higher-level camera API.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import logging
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping

import requests

from .errors import (
    LumixCameraError,
    LumixConnectionError,
    LumixNotConnectedError,
    LumixProtocolError,
    LumixTimeoutError,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CgiResponse:
    """Normalized result of a successful ``cam.cgi`` request.

    Keeping transport metadata together with the parsed Panasonic response
    gives higher layers a consistent record without exposing ``requests``
    response objects throughout the package.
    """
    operation: str
    url: str
    http_status: int
    result: str
    duration_seconds: float
    received_at: datetime
    raw_response: str
    root: ET.Element | None
    csv_fields: tuple[str, ...] | None = None


class _CgiTransport:
    """Provide serialized HTTP access to Panasonic ``cam.cgi``.

    A camera connection is represented by one reusable ``requests.Session``.
    Access to that session is protected by a re-entrant lock so concurrent
    callers cannot interleave commands on a device that expects ordered
    request/response exchanges.
    """

    def __init__(
        self,
        host: str,
        timeout: float,
        session_factory: Callable[[], requests.Session],
    ) -> None:
        self.host = host
        self.url = f"http://{host}/cam.cgi"
        self.timeout = timeout
        self._session_factory = session_factory
        self._session: requests.Session | None = None
        # A re-entrant lock is used because session lifecycle and requests share
        # the same synchronization boundary. ``RLock`` remains safe if future
        # code needs to re-enter that boundary from the same thread.
        self._request_lock = threading.RLock()

    def open(self) -> None:
        """Open the reusable HTTP session if it is not already active."""
        with self._request_lock:
            if self._session is None:
                session = self._session_factory()
                # The camera is reached directly on the local network. Ignoring
                # proxy-related environment variables prevents ``requests`` from
                # accidentally routing camera traffic through a system proxy.
                session.trust_env = False
                self._session = session

    def close(self) -> None:
        """Close the active HTTP session and return to a disconnected state."""
        with self._request_lock:
            session, self._session = self._session, None
            if session is not None:
                session.close()

    def request(
        self,
        mode: str,
        *,
        operation: str,
        params: Mapping[str, str] | None = None,
        csv_results: frozenset[str] | None = None,
        heartbeat: bool = False,
    ) -> _CgiResponse:
        """Send one camera-control request and return a normalized response.

        Network and protocol failures are translated into the exception types
        exposed by ``lumix_g7.errors``. Some Panasonic commands legitimately
        return CSV rather than XML; ``csv_results`` declares the accepted
        leading result tokens for those commands.
        """
        query = {"mode": mode}
        if params:
            query.update(params)
        request_url = (
            requests.Request("GET", self.url, params=query).prepare().url
            or self.url
        )

        with self._request_lock:
            session = self._session
            if session is None:
                raise LumixNotConnectedError("The HTTP session is not open")

            started = time.monotonic()
            LOGGER.debug(
                "cgi_request operation=%s heartbeat=%s url=%s",
                operation,
                heartbeat,
                request_url,
            )
            try:
                http_response = session.get(
                    self.url,
                    params=query,
                    timeout=self.timeout,
                )
            except requests.Timeout as exc:
                duration = time.monotonic() - started
                LOGGER.warning(
                    "cgi_timeout operation=%s heartbeat=%s duration=%.3fs",
                    operation,
                    heartbeat,
                    duration,
                )
                raise LumixTimeoutError(
                    operation,
                    f"{operation} timed out after {duration:.3f}s",
                    url=request_url,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc
            except requests.RequestException as exc:
                duration = time.monotonic() - started
                LOGGER.warning(
                    "cgi_connection_error operation=%s heartbeat=%s "
                    "duration=%.3fs error=%s: %s",
                    operation,
                    heartbeat,
                    duration,
                    type(exc).__name__,
                    exc,
                )
                raise LumixConnectionError(
                    operation,
                    f"{operation} failed: {type(exc).__name__}: {exc}",
                    url=request_url,
                    duration_seconds=duration,
                    cause=exc,
                ) from exc

            duration = time.monotonic() - started
            raw_response = http_response.text
            received_at = datetime.now(timezone.utc)
            LOGGER.debug(
                "cgi_response operation=%s heartbeat=%s http_status=%d "
                "duration=%.3fs body=%r",
                operation,
                heartbeat,
                http_response.status_code,
                duration,
                raw_response,
            )

            if not http_response.ok:
                raise LumixConnectionError(
                    operation,
                    f"HTTP {http_response.status_code} for {operation}",
                    url=http_response.url,
                    duration_seconds=duration,
                    http_status=http_response.status_code,
                    raw_response=raw_response,
                )

            root, result, access_fields = self._parse_response(
                operation, raw_response, csv_results
            )
            response = _CgiResponse(
                operation=operation,
                url=http_response.url,
                http_status=http_response.status_code,
                result=result,
                duration_seconds=duration,
                received_at=received_at,
                raw_response=raw_response,
                root=root,
                csv_fields=access_fields,
            )
            if result != "ok":
                raise LumixCameraError(
                    operation,
                    result,
                    raw_response=raw_response,
                    http_status=http_response.status_code,
                )
            return response

    @staticmethod
    def _parse_response(
        operation: str,
        raw_response: str,
        csv_results: frozenset[str] | None,
    ) -> tuple[ET.Element | None, str, tuple[str, ...] | None]:
        """Parse Panasonic XML responses, with explicit support for known CSV forms."""
        try:
            root = ET.fromstring(raw_response)
        except ET.ParseError as exc:
            if csv_results is not None:
                fields = tuple(field.strip() for field in raw_response.split(","))
                if fields and fields[0] in csv_results:
                    return None, "ok", fields
            raise LumixProtocolError(
                operation,
                f"Invalid Panasonic response for {operation}",
                raw_response=raw_response,
                cause=exc,
            ) from exc

        result_node = root.find("result")
        if result_node is None or not (result_node.text or "").strip():
            raise LumixProtocolError(
                operation,
                f"Missing Panasonic result for {operation}",
                raw_response=raw_response,
            )
        return root, (result_node.text or "").strip(), None
