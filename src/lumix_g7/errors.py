"""
Lumix G7 Vision — Package-specific exceptions

Defines the exception hierarchy used throughout ``lumix_g7``. These classes
translate network, protocol, camera-state, and media-discovery failures into
domain-specific errors so callers can distinguish what went wrong without
depending on implementation details from ``requests`` or XML parsing.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

from datetime import datetime


class LumixError(RuntimeError):
    """Base class for all errors intentionally exposed by the package.

    Catching ``LumixError`` handles any library-defined failure, while catching
    a more specific subclass allows callers to react differently to connection,
    protocol, camera, or recovery-related problems.
    """


class LumixConnectionError(LumixError):
    """Represent a failure while communicating with the camera over HTTP.

    Besides the human-readable message, the exception keeps diagnostic context
    such as the operation name, URL, elapsed time, HTTP status, raw response,
    and original exception when available.
    """

    def __init__(
        self,
        operation: str,
        message: str,
        *,
        url: str | None = None,
        duration_seconds: float | None = None,
        cause: Exception | None = None,
        http_status: int | None = None,
        raw_response: str | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.url = url
        self.duration_seconds = duration_seconds
        self.cause = cause
        self.http_status = http_status
        self.raw_response = raw_response


class LumixTimeoutError(LumixConnectionError):
    """The camera did not answer within the configured HTTP timeout.

    This describes a network/request timeout and is distinct from
    ``LumixDiscoveryTimeoutError``, where the camera is responding but a newly
    captured media item has not appeared within the discovery deadline.
    """


class LumixCaptureUncertainError(LumixConnectionError):
    """Report a capture whose physical outcome cannot be confirmed.

    The command may already have produced a photograph even though its reply was
    lost or could not be parsed. Because capture is not idempotent, callers must
    not blindly resend it: recovery should determine what happened without
    risking a duplicate physical image.
    """


class LumixProtocolError(LumixError):
    """The camera returned data that does not satisfy the expected protocol.

    Typical examples include malformed XML, missing required fields, or a
    response shape that cannot be interpreted safely.
    """

    def __init__(
        self,
        operation: str,
        message: str,
        *,
        raw_response: str | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.raw_response = raw_response
        self.cause = cause


class LumixCameraError(LumixError):
    """The camera replied successfully at the transport level but rejected the operation.

    This distinction matters because an HTTP exchange can succeed while the
    Panasonic CGI response itself reports an ``err_*`` result.
    """

    def __init__(
        self,
        operation: str,
        result: str,
        *,
        raw_response: str,
        http_status: int,
    ) -> None:
        super().__init__(f"Lumix rejected {operation}: result={result!r}")
        self.operation = operation
        self.result = result
        self.raw_response = raw_response
        self.http_status = http_status


class LumixNotConnectedError(LumixError):
    """An operation was requested before a usable camera session was established."""


class LumixConnectionLostError(LumixError):
    """A previously established session was declared lost after keepalive failure.

    This is different from ``LumixNotConnectedError``: the camera had been
    connected successfully, but the background keepalive could no longer
    confirm that the session remained usable.
    """

    def __init__(
        self,
        message: str = "The Lumix connection has been lost",
        *,
        occurred_at: datetime | None = None,
        cause: LumixError | None = None,
    ) -> None:
        super().__init__(message)
        self.occurred_at = occurred_at
        self.cause = cause


class LumixDiscoveryTimeoutError(LumixError):
    """No new media item appeared within the discovery deadline.

    Media discovery compares the ContentDirectory against a baseline of known
    item identities. This exception means the camera continued to answer, but
    no new item appeared before the polling deadline. It therefore describes a
    discovery failure rather than a network timeout.
    """

    def __init__(
        self,
        message: str,
        *,
        baseline_count: int,
        discovery_timeout: float,
        polls: int,
    ) -> None:
        super().__init__(message)
        self.baseline_count = baseline_count
        self.discovery_timeout = discovery_timeout
        self.polls = polls
