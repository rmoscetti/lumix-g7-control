from __future__ import annotations

from datetime import datetime


class LumixError(RuntimeError):
    """Base class for all library errors."""


class LumixConnectionError(LumixError):
    """The HTTP request could not be completed successfully."""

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
    """The camera did not answer within the configured HTTP timeout."""


class LumixCaptureUncertainError(LumixConnectionError):
    """Raised when capture() was sent but its physical outcome cannot be
    confirmed from the response.

    Because capture is not idempotent, the caller must not blindly
    resend the command. This includes lost responses and responses that
    cannot be parsed well enough to confirm the Panasonic result.
    """


class LumixProtocolError(LumixError):
    """The camera returned an invalid or unexpected protocol response."""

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
    """The CGI service returned a Panasonic error result."""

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
    """An operation requires a successfully initialized session."""


class LumixConnectionLostError(LumixError):
    """The keepalive exhausted its retry policy and the session was lost."""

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

    The ContentDirectory was polled until ``discovery_timeout`` elapsed
    without the item identity set growing beyond the baseline. This is a
    polling deadline, not an HTTP timeout: the camera answered, but no
    new resource was found in time.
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
