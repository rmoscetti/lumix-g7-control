"""
Lumix G7 Vision — High-level camera interface

Defines ``LumixCamera``, the main public interface used to control a Panasonic
Lumix DMC-G7. The class coordinates the low-level CGI control client and media
client, exposes camera settings as typed Python objects, manages connection
state and keepalive, and provides safe transitions between recording and media
playback modes.

The module intentionally keeps protocol details behind a higher-level API:
callers work with camera concepts such as ISO, aperture, shutter speed, media
items, and connection state rather than constructing Panasonic HTTP requests
directly.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Collection
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterator, Mapping, TypeVar

import requests

from ._media_client import _MediaHttpClient
from ._control_client import _CgiResponse, _CgiTransport
from ._setting_values import (
    SHUTTER_DISPLAY_BY_RAW,
    SHUTTER_RAW_BY_DISPLAY,
    normalize_shutter_raw,
    parse_fraction_256,
    shutter_seconds,
)
from .errors import (
    LumixCaptureUncertainError,
    LumixConnectionError,
    LumixConnectionLostError,
    LumixDiscoveryTimeoutError,
    LumixError,
    LumixNotConnectedError,
    LumixProtocolError,
)
from .models import (
    AccessInfo,
    ApertureSetting,
    CameraMediaItem,
    CameraResource,
    CameraState,
    CapabilityInfo,
    CommandResult,
    ConnectionState,
    FailureInfo,
    FocusPosition,
    IsoSetting,
    LensInfo,
    MediaDownloadResult,
    MenuInfo,
    MenuItem,
    PictureQualitySetting,
    SettingValue,
    ShutterSpeedSetting,
    _optional_int,
)

LOGGER = logging.getLogger(__name__)
T = TypeVar("T")

ACCESS_RESULTS = frozenset({"ok", "ok_under_research"})
TRACE_RESULTS = frozenset({"ok"})

ISO_SENSITIVITIES = frozenset(
    {
        200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500,
        3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600,
    }
)
ISO_AUTO_VALUES = frozenset({"auto"})

# These shutter values are accepted or echoed by the protocol but are not
# actually applied by the tested G7. Speeds faster than 1/4000 are silently
# clamped to 1/4000 on the physical camera, while Bulb is not yet supported.
# Keeping them explicit prevents protocol acceptance from being mistaken for
# confirmed photographic behavior.
SHUTTER_SPEED_UNSUPPORTED = frozenset(
    {
        "3158/256",
        "3243/256",
        "3328/256",
        "3414/256",
        "3499/256",
        "3584/256",
        "16384/256",
    }
)

# Panasonic represents aperture settings with integer protocol keys rather
# than the familiar f-number shown to photographers. This table translates the
# documented keys into display values such as ``"5.6"`` and ``"8"``.
APERTURE_BY_KEY = {
    392: "1.7",
    427: "1.8",
    512: "2.0",
    598: "2.2",
    683: "2.5",
    768: "2.8",
    854: "3.2",
    938: "3.5",
    1024: "4.0",
    1110: "4.5",
    1195: "5.0",
    1280: "5.6",
    1366: "6.3",
    1451: "7.1",
    1536: "8",
    1622: "9",
    1707: "10",
    1792: "11",
    1878: "13",
    1963: "14",
    2048: "16",
    2134: "18",
    2219: "20",
    2304: "22",
}
APERTURE_BY_DISPLAY = {display: key for key, display in APERTURE_BY_KEY.items()}

# Picture-quality values exposed by the G7 menu and confirmed on the physical
# camera. Values advertised by the protocol but disabled on this model are not
# accepted merely because they appear in the menu description.
PICTURE_QUALITY_VALUES = frozenset(
    {"fine", "standard", "raw_fine", "raw_standard", "raw"}
)

# White-balance presets that can be applied directly. Kelvin white balance is
# handled separately because the camera requires a different two-step protocol
# sequence for ``color_temp``.
WHITE_BALANCE_PRESETS = frozenset(
    {"auto", "daylight", "cloudy", "shade", "halogen", "flash"}
)

# Kelvin limits and increment advertised by the G7 menu and verified on the
# physical camera. Keeping these limits explicit allows invalid requests to be
# rejected before any command is sent.
WHITE_BALANCE_TEMPERATURE_MIN = 2500
WHITE_BALANCE_TEMPERATURE_MAX = 10000
WHITE_BALANCE_TEMPERATURE_STEP = 100


class LumixCamera:
    """High-level connection to a Panasonic Lumix DMC-G7.

    ``LumixCamera`` is the public façade of the package. It owns the control and
    media HTTP clients, tracks connection state, translates protocol responses
    into typed models, and maintains the remote session with a background
    ``getstate`` keepalive.

    The default keepalive interval is 300 seconds. On the tested DMC-G7
    (firmware D2.80), the remote session remained usable after five minutes
    without traffic; the camera's actual idle timeout is unknown.
    """

    def __init__(
        self,
        host: str = "192.168.54.1",
        *,
        timeout: float = 5.0,
        keepalive_interval: float = 300.0,
        keepalive_retries: int = 2,
        keepalive_retry_delay: float = 2.0,
        read_retries: int = 2,
        read_retry_delay: float = 0.2,
        access_delay: float = 2.0,
        device_id: str = "0",
        device_name: str = "Lumix Link Desktop",
        _session_factory: Callable[[], requests.Session] = requests.Session,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if keepalive_interval <= 0:
            raise ValueError("keepalive_interval must be greater than zero")
        if keepalive_retries < 0:
            raise ValueError("keepalive_retries cannot be negative")
        if keepalive_retry_delay < 0:
            raise ValueError("keepalive_retry_delay cannot be negative")
        if read_retries < 0:
            raise ValueError("read_retries cannot be negative")
        if read_retry_delay < 0:
            raise ValueError("read_retry_delay cannot be negative")
        if access_delay < 0:
            raise ValueError("access_delay cannot be negative")

        host = host.removeprefix("http://").removeprefix("https://").rstrip("/")
        if not host:
            raise ValueError("host cannot be empty")

        self.host = host
        self.timeout = timeout
        self.keepalive_interval = keepalive_interval
        self.keepalive_retries = keepalive_retries
        self.keepalive_retry_delay = keepalive_retry_delay
        self.read_retries = read_retries
        self.read_retry_delay = read_retry_delay
        self.access_delay = access_delay
        self.device_id = device_id
        self.device_name = device_name

        self._transport = _CgiTransport(host, timeout, _session_factory)
        self._content_client = _MediaHttpClient(host, timeout, _session_factory)
        # State and lifecycle use separate locks because reading cached state is
        # much more frequent than opening or closing the whole camera connection.
        self._state_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()

        # ``media_mode()`` temporarily places the camera in playmode, where a
        # simultaneous keepalive ``getstate`` could interfere with media access.
        # This gate therefore serializes playmode sections and heartbeats.
        self._playmode_gate = threading.RLock()
        self._stop_event = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._connection_state = ConnectionState.DISCONNECTED
        self._access_info: AccessInfo | None = None
        self._camera_state: CameraState | None = None
        self._last_heartbeat_at: datetime | None = None
        self._last_error: FailureInfo | None = None

    @property
    def connection_state(self) -> ConnectionState:
        with self._state_lock:
            return self._connection_state

    @property
    def is_connected(self) -> bool:
        return self.connection_state is ConnectionState.CONNECTED

    @property
    def keepalive_active(self) -> bool:
        with self._state_lock:
            thread = self._keepalive_thread
            return thread is not None and thread.is_alive()

    @property
    def last_heartbeat_at(self) -> datetime | None:
        with self._state_lock:
            return self._last_heartbeat_at

    @property
    def last_error(self) -> FailureInfo | None:
        with self._state_lock:
            return self._last_error

    @property
    def access_info(self) -> AccessInfo | None:
        with self._state_lock:
            return self._access_info

    @property
    def cached_state(self) -> CameraState | None:
        with self._state_lock:
            return self._camera_state

    def connect(self) -> LumixCamera:
        """Initialize remote control and start the background keepalive.

        Reconnecting always creates fresh control and media sessions rather than
        reusing potentially stale network state. The handshake requests access,
        switches the camera to recording mode, and verifies the resulting state
        before the connection is considered established.

        Returning ``self`` allows the method to support Python's context-manager
        protocol, so ``with LumixCamera(...) as camera:`` automatically connects
        on entry and closes on exit.
        """
        with self._lifecycle_lock:
            if self.connection_state is ConnectionState.CONNECTED:
                return self
            self._stop_previous_worker()
            self._set_connection_state(ConnectionState.CONNECTING)
            self._stop_event.clear()
            with self._state_lock:
                self._access_info = None
                self._camera_state = None
                self._last_heartbeat_at = None
                self._last_error = None
            LOGGER.info("connection_start host=%s", self.host)

            try:
                self._transport.close()
                self._content_client.close()
                self._transport.open()
                self._content_client.open()
                access_response = self._transport.request(
                    "accctrl",
                    operation="req_acc",
                    params={
                        "type": "req_acc",
                        "value": self.device_id,
                        "value2": self.device_name,
                    },
                    csv_results=ACCESS_RESULTS,
                )
                if self.access_delay:
                    time.sleep(self.access_delay)
                self._transport.request(
                    "camcmd",
                    operation="recmode",
                    params={"value": "recmode"},
                )
                state = self._request_state(operation="connect_getstate")
                if state.camera_mode != "rec":
                    raise LumixProtocolError(
                        "connect_getstate",
                        "Lumix did not enter recmode "
                        f"(cammode={state.camera_mode!r})",
                    )
            except LumixError as exc:
                self._record_error("connect", exc, heartbeat=False)
                self._transport.close()
                self._content_client.close()
                self._set_connection_state(ConnectionState.DISCONNECTED)
                LOGGER.error("connection_failed host=%s error=%s", self.host, exc)
                raise
            except BaseException:
                self._transport.close()
                self._content_client.close()
                self._set_connection_state(ConnectionState.DISCONNECTED)
                LOGGER.debug("connection_interrupted host=%s", self.host)
                raise

            with self._state_lock:
                self._access_info = self._parse_access_info(access_response)
                self._camera_state = state
                self._connection_state = ConnectionState.CONNECTED
                worker = threading.Thread(
                    target=self._keepalive_worker,
                    name=f"lumix-keepalive-{self.host}",
                    daemon=True,
                )
                self._keepalive_thread = worker
            worker.start()
            LOGGER.info(
                "connection_established host=%s keepalive_interval=%.3fs",
                self.host,
                self.keepalive_interval,
            )
            return self

    def get_state(self) -> CameraState:
        """Request the current camera state independently of the heartbeat."""
        state = self._read(
            "get_state", lambda: self._request_state(operation="get_state")
        )
        with self._state_lock:
            self._camera_state = state
        return state

    def get_setting(self, name: str) -> SettingValue:
        """Read a setting by its Panasonic CGI name."""
        if not name:
            raise ValueError("name cannot be empty")
        return self._read(
            f"get_setting_{name}",
            lambda: self._parse_setting(
                self._transport.request(
                    "getsetting",
                    operation=f"get_setting_{name}",
                    params={"type": name},
                ),
                name,
            ),
        )

    def get_iso(self) -> IsoSetting:
        setting = self.get_setting("iso")
        automatic = setting.raw_value in {"auto", "i_iso"}
        try:
            iso = None if automatic else int(setting.raw_value)
        except ValueError:
            iso = None
        return IsoSetting(
            setting.name,
            setting.raw_value,
            setting.received_at,
            iso,
            automatic,
        )

    def set_iso(self, value: int | str) -> CommandResult:
        """Set the ISO sensitivity using a value verified on the G7.

        Accepts only the sensitivities the project G7 really applies with
        its 1/3 EV step (sweep-verified, firmware D2.80):
        ``ISO_SENSITIVITIES`` = 200, 250, 320, 400, 500, 640, 800, 1000,
        1250, 1600, 2000, 2500, 3200, 4000, 5000, 6400, 8000, 10000, 12800,
        16000, 20000, 25600, or ``ISO_AUTO_VALUES`` = {"auto"}. Numeric
        strings such as ``"800"`` are accepted too.

        Values the camera would silently change are rejected with
        ``ValueError`` instead of hidden rounding: 100/125/160 (snapped to
        200, below base ISO) and ``i_iso`` (accepted but ignored by the
        camera). If the physical ISO step is later switched to 1 EV the
        third-stop values snap again to full stops; there is no automatic
        rounding in the library, so always re-read with :meth:`get_iso` to
        learn the value actually applied.

        Sends a single ``setsetting`` without automatic retries; check the
        returned ``CommandResult`` and re-read with :meth:`get_iso` to
        confirm the camera applied the change.
        """
        raw_value: str
        if isinstance(value, int):
            if value not in ISO_SENSITIVITIES:
                raise ValueError(
                    f"ISO {value} is not declared by the DMC-G7 allmenu; "
                    f"choose from {sorted(ISO_SENSITIVITIES)} or auto"
                )
            raw_value = str(value)
        elif isinstance(value, str):
            if value in ISO_AUTO_VALUES:
                raw_value = value
            else:
                try:
                    sensitivity = int(value)
                except ValueError:
                    raise ValueError(
                        f"ISO {value!r} is not supported; use a declared "
                        "sensitivity or auto"
                    ) from None
                if sensitivity not in ISO_SENSITIVITIES:
                    raise ValueError(
                        f"ISO {value} is not declared by the DMC-G7 allmenu; "
                        f"choose from {sorted(ISO_SENSITIVITIES)} or auto"
                    )
                raw_value = str(sensitivity)
        else:
            raise TypeError("value must be an int sensitivity or auto")
        response = self._write(
            "setsetting",
            "set_iso",
            {"type": "iso", "value": raw_value},
        )
        return self._command_result(response)

    def set_shutter_speed(self, value: str) -> CommandResult:
        """Set the shutter speed.

        ``value`` is either a display string from
        ``SHUTTER_DISPLAY_BY_RAW`` (e.g. ``"1000"`` for 1/1000s, ``"1.3s"``
        for 1.3 seconds) or the raw Panasonic fraction (e.g.
        ``"2560/256"``). See ``lumix_g7.SHUTTER_DISPLAY_BY_RAW`` for the
        full list. Unknown values raise ``ValueError``.

        Verified on the real G7 (physical display): the maximum really
        applicable shutter speed is 1/4000 (``3072/256``); every value
        faster (1/5000..1/16000) is silently clamped to 1/4000 and is
        rejected by this setter (see ``SHUTTER_SPEED_UNSUPPORTED``).
        IMPORTANT quirk: the value returned by ``getsetting`` after such a
        write is not proof the speed was applied; the display is the
        truth. Long exposures (1.3s..50s) are accepted and written in
        signed form (``-256/256`` for 2s); the camera reports them back in
        unsigned 16-bit form (``65280/256``), which
        :meth:`get_shutter_speed` normalizes to the signed form. Bulb is
        not supported yet.

        Sends a single ``setsetting`` without automatic retries; check the
        returned ``CommandResult`` and re-read with
        :meth:`get_shutter_speed` to confirm the value actually applied.
        """
        if not isinstance(value, str):
            raise TypeError("value must be a shutter speed string")
        raw_value = SHUTTER_RAW_BY_DISPLAY.get(value, value)
        if raw_value not in SHUTTER_DISPLAY_BY_RAW:
            raise ValueError(
                f"shutter speed {value!r} is not in the G7 mapping; "
                "use a display value from SHUTTER_DISPLAY_BY_RAW or a "
                "raw fraction such as '2560/256'"
            )
        if raw_value in SHUTTER_SPEED_UNSUPPORTED:
            raise ValueError(
                f"shutter speed {raw_value} is not really applicable on "
                "the DMC-G7 (verified: faster than 1/4000 clamps to "
                "1/4000; bulb not supported); choose a value up to 1/4000"
            )
        response = self._write(
            "setsetting",
            "set_shutter_speed",
            {"type": "shtrspeed", "value": raw_value},
        )
        return self._command_result(response)

    def get_shutter_speed(self) -> ShutterSpeedSetting:
        setting = self.get_setting("shtrspeed")
        raw = normalize_shutter_raw(setting.raw_value)
        display = SHUTTER_DISPLAY_BY_RAW.get(raw)
        return ShutterSpeedSetting(
            setting.name,
            raw,
            setting.received_at,
            display,
            shutter_seconds(display),
            display == "B",
        )

    def get_aperture(self) -> ApertureSetting:
        setting = self.get_setting("focal")
        numerator = parse_fraction_256(setting.raw_value)
        if numerator in APERTURE_BY_KEY:
            f_number = float(APERTURE_BY_KEY[numerator])
        elif numerator is not None:
            f_number = round(2 ** (numerator / 512), 1)
        else:
            f_number = None
        return ApertureSetting(
            setting.name,
            setting.raw_value,
            setting.received_at,
            f_number,
        )

    def set_aperture(self, value: int | str) -> CommandResult:
        """Set the aperture.

        ``value`` is one of:
        - a display string from ``APERTURE_BY_KEY`` (e.g. ``"8"``, ``"5.6"``);
        - the raw key (e.g. ``1536``) or its string form (``"1536"``);
        - the full Panasonic fraction as read back (e.g. ``"1536/256"``).

        Only the 24 keys declared by the sources (GMaster) are accepted;
        unknown values raise ``ValueError``. The write uses the Panasonic
        fraction format ``<key>/256`` (as libgphoto2 does; the bare key
        format of GMaster is rejected with ``err_param`` by the G7). The
        range the lens really applies is declared by the lens info
        (open/closed aperture at the current zoom); values outside it may
        be clamped by the camera, so always re-read with
        :meth:`get_aperture` to learn the applied value.

        Sends a single ``setsetting`` without automatic retries.
        """
        if isinstance(value, int):
            key = value
        elif isinstance(value, str):
            if value in APERTURE_BY_DISPLAY:
                key = APERTURE_BY_DISPLAY[value]
            elif value.isdigit() and int(value) in APERTURE_BY_KEY:
                key = int(value)
            elif parse_fraction_256(value) in APERTURE_BY_KEY:
                key = int(value.partition("/")[0])
            else:
                raise ValueError(
                    f"aperture {value!r} is not in the G7 aperture table; "
                    "use a display value such as '8' or a key from "
                    "APERTURE_BY_KEY"
                )
        else:
            raise TypeError("value must be an int key or display string")
        if key not in APERTURE_BY_KEY:
            raise ValueError(
                f"aperture key {value} is not in the G7 aperture table; "
                f"choose from {sorted(APERTURE_BY_KEY)}"
            )
        response = self._write(
            "setsetting",
            "set_aperture",
            {"type": "focal", "value": f"{key}/256"},
        )
        return self._command_result(response)

    def get_picture_quality(self) -> PictureQualitySetting:
        setting = self.get_setting("quality")
        parts = setting.raw_value.split("_")
        includes_raw = "raw" in parts
        jpeg_quality = next(
            (quality for quality in ("fine", "standard") if quality in parts),
            None,
        )
        return PictureQualitySetting(
            setting.name,
            setting.raw_value,
            setting.received_at,
            includes_raw,
            jpeg_quality is not None,
            jpeg_quality,
        )

    def set_picture_quality(self, value: str) -> CommandResult:
        """Set the picture quality.

        ``value`` must be one of the values the real G7 confirmed and
        declares (mpo values are disabled on this camera and rejected):

        - ``"fine"`` — JPEG Fine;
        - ``"standard"`` — JPEG Standard;
        - ``"raw_fine"`` — RAW + JPEG Fine;
        - ``"raw_standard"`` — RAW + JPEG Standard;
        - ``"raw"`` — RAW only.

        Unknown values raise ``ValueError``. Sends a single ``setsetting``
        without automatic retries; re-read with :meth:`get_picture_quality`
        to confirm the applied value.
        """
        if not isinstance(value, str):
            raise TypeError("value must be a picture quality string")
        if value not in PICTURE_QUALITY_VALUES:
            raise ValueError(
                f"picture quality {value!r} is not confirmed on the G7; "
                f"choose from {sorted(PICTURE_QUALITY_VALUES)}"
            )
        response = self._write(
            "setsetting",
            "set_picture_quality",
            {"type": "quality", "value": value},
        )
        return self._command_result(response)

    def set_white_balance(self, value: str) -> CommandResult:
        """Set a white balance preset.

        ``value`` must be one of the simple presets the real G7 declares
        and confirms:

        - ``"auto"`` — AWB;
        - ``"daylight"``;
        - ``"cloudy"``;
        - ``"shade"``;
        - ``"halogen"``;
        - ``"flash"``.

        ``white_set1`` .. ``white_set4`` and the fine adjustment option
        are NOT accepted (future work). ``color_temp`` is NOT accepted
        as a direct preset by ``set_white_balance()``; Kelvin white
        balance is supported through
        ``set_white_balance_temperature()``. Unknown values raise
        ``ValueError``. Sends a single
        ``setsetting`` without automatic retries; re-read with
        ``get_setting("whitebalance")`` to confirm the applied value.
        """
        if not isinstance(value, str):
            raise TypeError("value must be a white balance preset string")
        if value not in WHITE_BALANCE_PRESETS:
            raise ValueError(
                f"white balance {value!r} is not a confirmed G7 preset; "
                f"choose from {sorted(WHITE_BALANCE_PRESETS)}"
            )
        response = self._write(
            "setsetting",
            "set_white_balance",
            {"type": "whitebalance", "value": value},
        )
        return self._command_result(response)

    def set_white_balance_temperature(self, kelvin: int) -> CommandResult:
        """Set the white balance color temperature in Kelvin.

        ``kelvin`` must be within ``WHITE_BALANCE_TEMPERATURE_MIN`` (2500)
        and ``WHITE_BALANCE_TEMPERATURE_MAX`` (10000) in steps of
        ``WHITE_BALANCE_TEMPERATURE_STEP`` (100), as declared by the G7
        allmenu and verified on the real camera (2500/5000/10000 shown on
        the physical display).

        The G7 requires **two separate writes** (verified): the combined
        ``value=color_temp&value2=<kelvin>`` command is silently ignored
        unless the camera is already in ``color_temp`` mode, so the
        setter first activates ``color_temp`` and then writes the Kelvin
        value. Each write is a single ``setsetting`` without automatic
        retries; re-read with ``get_setting("whitebalance")`` and
        ``get_current_menu().find("menu_item_id_whitebalance_color_temp")``
        (attribute ``option2``) to confirm.
        """
        if not isinstance(kelvin, int):
            raise TypeError("kelvin must be an integer")
        if not (
            WHITE_BALANCE_TEMPERATURE_MIN
            <= kelvin
            <= WHITE_BALANCE_TEMPERATURE_MAX
        ):
            raise ValueError(
                f"kelvin must be between {WHITE_BALANCE_TEMPERATURE_MIN} "
                f"and {WHITE_BALANCE_TEMPERATURE_MAX}"
            )
        if kelvin % WHITE_BALANCE_TEMPERATURE_STEP:
            raise ValueError(
                f"kelvin must be a multiple of {WHITE_BALANCE_TEMPERATURE_STEP}"
            )
        self._write(
            "setsetting",
            "set_white_balance_temperature",
            {"type": "whitebalance", "value": "color_temp"},
        )
        response = self._write(
            "setsetting",
            "set_white_balance_temperature",
            {
                "type": "whitebalance",
                "value": "color_temp",
                "value2": str(kelvin),
            },
        )
        return self._command_result(response)

    def capture(self) -> CommandResult:
        """Trigger exactly one physical exposure.

        A successful CGI reply confirms that the command was accepted, but it
        does not mean the new image is already visible through the media
        service. Media discovery is therefore a separate operation.

        Capture is intentionally never retried automatically because it is not
        idempotent: sending the command twice can create two photographs. If the
        reply is lost or cannot be parsed, ``LumixCaptureUncertainError`` marks
        the outcome as unknown so higher-level recovery can proceed without
        blindly taking another image.
        """
        self._require_connected()
        try:
            response = self._transport.request(
                "camcmd",
                operation="capture",
                params={"value": "capture"},
            )
        except LumixConnectionError as exc:
            self._record_error("capture", exc, heartbeat=False, attempt=1)
            raise LumixCaptureUncertainError(
                "capture",
                "capture response lost: the camera may still have taken "
                "the photo; the outcome on the camera is unknown, do not "
                "retry capture() automatically",
                url=exc.url,
                duration_seconds=exc.duration_seconds,
                cause=exc,
                http_status=exc.http_status,
                raw_response=exc.raw_response,
            ) from exc
        except LumixProtocolError as exc:
            self._record_error("capture", exc, heartbeat=False, attempt=1)
            raise LumixCaptureUncertainError(
                "capture",
                "capture response unparseable: the camera may still have "
                "taken the photo; the outcome on the camera is unknown, "
                "do not retry capture() automatically",
                cause=exc,
                raw_response=exc.raw_response,
            ) from exc
        except LumixError as exc:
            self._record_error("capture", exc, heartbeat=False, attempt=1)
            raise
        return self._command_result(response)

    @contextmanager
    def media_mode(self) -> Iterator[LumixCamera]:
        """Temporarily switch the camera to playmode for media access.

        The tested G7 exposes ContentDirectory browsing reliably in playmode,
        whereas capture itself belongs in recmode. This context manager makes
        that temporary state change explicit and always attempts to restore
        recmode when the block exits.

        ``@contextmanager`` lets a generator implement Python's ``with``
        protocol: execution pauses at ``yield`` while the caller's block runs,
        then resumes for cleanup. If both the block and restoration fail, the
        original block error remains primary so cleanup does not hide the cause
        of the operation's failure.
        """
        self._require_connected()
        with self._playmode_gate:
            try:
                self._write(
                    "camcmd", "media_mode_enter", {"value": "playmode"}
                )
            except LumixError:
                self._restore_recmode("media_mode_enter")
                raise
            body_failed = False
            try:
                yield self
            except BaseException:
                body_failed = True
                raise
            finally:
                restore_error = self._restore_recmode("media_mode_exit")
                if restore_error is not None and not body_failed:
                    raise restore_error

    def _restore_recmode(self, operation: str) -> LumixError | None:
        try:
            self._write(
                "camcmd", "media_mode_exit_recmode", {"value": "recmode"}
            )
        except LumixError as exc:
            LOGGER.error(
                "media_mode_exit_recmode_failed host=%s operation=%s error=%s",
                self.host,
                operation,
                exc,
            )
            return exc
        return None

    def get_media_list(self) -> tuple[CameraMediaItem, ...]:
        """Enumerate the camera's media items through the ContentDirectory.

        Sends paginated SOAP Browse requests to the ContentDirectory
        service (port 60606 on the tested G7) until the whole listing is
        collected; no single-page assumption and no ordering assumption
        are made. Item identity is the ``item_id`` returned by the
        service and is never derived from the filename or from the
        position in the listing. Containers are tolerated if the
        protocol returns them.

        On the tested DMC-G7 this requires playmode: call it inside
        :meth:`media_mode` (in recmode the camera answers UPnPError 701
        and ``LumixProtocolError`` is raised). The read is idempotent
        and retried with the library's ``read_retries`` policy.
        """
        return self._read(
            "get_media_list",
            lambda: self._content_client.list_all("get_media_list"),
        )

    def discover_new_media(
        self,
        baseline: Collection[str] | Collection[CameraMediaItem],
        *,
        poll_interval: float = 1.0,
        discovery_timeout: float = 30.0,
    ) -> tuple[CameraMediaItem, ...]:
        """Poll the ContentDirectory and return items not in the baseline.

        New resources are identified exclusively by the difference
        between the ``item_id`` sets (``after_ids - before_ids``); the
        filename numbering is never used (it can have gaps) and no
        ``N -> N+1`` or last-item logic is applied.

        ``baseline`` is required: a collection of
        :class:`CameraMediaItem` (e.g. a previous :meth:`get_media_list`
        result) or a collection of item id strings. There is no implicit
        baseline from the first enumeration: in the post-capture
        workflow the new file may already be present in the first
        listing, and absorbing it into the baseline would hide it. The
        listing is rebuilt fully at every poll, pagination included.

        The camera is polled every ``poll_interval`` seconds until new
        items appear or ``discovery_timeout`` seconds elapse, in which
        case ``LumixDiscoveryTimeoutError`` is raised. ContentDirectory
        faults (e.g. UPnPError 701 while in recmode) propagate
        immediately according to their semantics; only connection-type
        errors are retried by the underlying ``_read`` policy.

        Requires playmode (call inside :meth:`media_mode`). This method
        never captures: ``capture()`` stays explicit and is called
        exactly once by the caller between the baseline and this call.
        """
        self._require_connected()
        if baseline is None:
            raise TypeError(
                "baseline is required: pass a previous get_media_list() "
                "result or a collection of item ids"
            )
        if poll_interval < 0:
            raise ValueError("poll_interval cannot be negative")
        if discovery_timeout <= 0:
            raise ValueError("discovery_timeout must be greater than zero")

        baseline_ids: set[str] = set()
        for entry in baseline:
            if isinstance(entry, CameraMediaItem):
                if entry.item_id is not None:
                    baseline_ids.add(entry.item_id)
            else:
                baseline_ids.add(str(entry))

        deadline = time.monotonic() + discovery_timeout
        polls = 0
        while True:
            items = self.get_media_list()
            polls += 1
            new_items = tuple(
                item
                for item in items
                if item.item_id is not None
                and item.item_id not in baseline_ids
            )
            if new_items:
                return new_items
            if time.monotonic() >= deadline:
                exc = LumixDiscoveryTimeoutError(
                    "no new media item appeared within "
                    f"{discovery_timeout:.1f}s of ContentDirectory polling "
                    f"(baseline_count={len(baseline_ids)}, polls={polls})",
                    baseline_count=len(baseline_ids),
                    discovery_timeout=discovery_timeout,
                    polls=polls,
                )
                self._record_error("discover_new_media", exc, heartbeat=False)
                raise exc
            if poll_interval:
                time.sleep(poll_interval)

    def download_media(
        self,
        uri: str,
        destination: str | os.PathLike[str],
    ) -> MediaDownloadResult:
        """Download a resource using exactly the URI from its metadata.

        ``uri`` must be the ``uri`` of a :class:`CameraResource` returned
        by the ContentDirectory listing; it is never rebuilt from the
        filename. On the tested G7 resource URIs point at port 50001.

        The body is streamed chunk by chunk with no dependency on a
        Content-Length header or on HTTP Range support (both absent or
        unreliable on the tested DMC-G7). Data is written to a temporary
        sibling file and atomically renamed to ``destination`` on
        success, so the destination never keeps a partial file after an
        error. ``destination`` is controlled by the caller. The library
        does not validate the photographic content of the download: only
        the transfer is performed. Transport errors raise
        ``LumixTimeoutError``/``LumixConnectionError``; non-2xx HTTP
        statuses raise ``LumixConnectionError``.
        """
        self._require_connected()
        if not isinstance(uri, str) or not uri:
            raise ValueError("uri must be a non-empty string")
        try:
            return self._content_client.download(
                "download_media", uri=uri, destination=destination
            )
        except LumixError as exc:
            self._record_error("download_media", exc, heartbeat=False, attempt=1)
            raise

    def get_capabilities(self) -> CapabilityInfo:
        """Read the camera's advertised command and feature lists."""
        return self._read_info(
            "capability", self._parse_capabilities
        )

    def get_all_menu(self) -> MenuInfo:
        """Read the complete camera menu description."""
        return self._read_info("allmenu", self._parse_menu)

    def get_current_menu(self) -> MenuInfo:
        """Read currently available menu values and enablement."""
        return self._read_info("curmenu", self._parse_menu)

    def get_lens_info(self) -> LensInfo:
        """Read the attached lens limits and power-zoom capability."""
        return self._read(
            "get_info_lens",
            lambda: self._parse_lens(
                self._transport.request(
                    "getinfo",
                    operation="get_info_lens",
                    params={"type": "lens"},
                    csv_results=ACCESS_RESULTS,
                )
            ),
        )

    def trigger_one_shot_autofocus(self) -> CommandResult:
        """Run momentary autofocus without changing focus or AF mode."""
        response = self._write(
            "camcmd",
            "trigger_one_shot_autofocus",
            {"value": "oneshot_af"},
        )
        return self._command_result(response)

    def set_focus_position(self, x: int, y: int) -> FocusPosition:
        """Position the AF area on the G7 via the touch_trace gesture.

        Coordinates are Panasonic raw protocol units in the 0..1000 range,
        origin top left (verified on DMC-G7 firmware D2.80); 0 and 1000
        are not directly reachable AF points. Requires the physical
        focus selector to be on MF; the camera echoes the nearest
        grid-aligned position in the final response.

        Verified settable area (grid sweep, D2.80): X in 296..703 and
        Y in 278..721 (raw units). Values outside are accepted but
        clamped by the camera to the nearest reachable edge; inside the
        range the mapping is ~1:1 with +/-1 raw unit rounding (e.g.
        400/500 is echoed as 399/500, 550 as 549). The focus point does
        not reach the frame edges because it is the center of the fixed
        size 1-area box. Occasional isolated ``err_reject`` responses
        can occur when the camera is busy; a subsequent call succeeds.
        """
        self._validate_thousandths(x, "x")
        self._validate_thousandths(y, "y")
        value2 = f"{x}/{y}"
        confirmed: tuple[int, int] | None = None
        last_response: _CgiResponse | None = None
        for stage in ("start", "continue", "stop"):
            operation = f"set_focus_position_{stage}"
            last_response = self._write(
                "camctrl",
                operation,
                {"type": "touch_trace", "value": stage, "value2": value2},
                csv_results=TRACE_RESULTS,
            )
            if last_response.csv_fields is not None and len(last_response.csv_fields) >= 3:
                try:
                    confirmed = (int(last_response.csv_fields[1]), int(last_response.csv_fields[2]))
                except ValueError:
                    confirmed = None
        assert last_response is not None
        return FocusPosition(
            x=x,
            y=y,
            confirmed_x=confirmed[0] if confirmed is not None else None,
            confirmed_y=confirmed[1] if confirmed is not None else None,
            raw_response=last_response.raw_response,
            received_at=last_response.received_at,
        )

    def close(self) -> None:
        """Stop keepalive, close the HTTP sessions and reset local state."""
        with self._lifecycle_lock:
            self._content_client.close()
            if self.connection_state is ConnectionState.DISCONNECTED:
                self._transport.close()
                return

            self._set_connection_state(ConnectionState.CLOSING)
            self._stop_event.set()
            thread = self._keepalive_thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=self.timeout + self.keepalive_retry_delay + 1.0)
                if thread.is_alive():
                    LOGGER.error(
                        "keepalive_stop_timeout host=%s thread=%s",
                        self.host,
                        thread.name,
                    )
            self._transport.close()
            with self._state_lock:
                self._keepalive_thread = None
                self._connection_state = ConnectionState.DISCONNECTED
            LOGGER.info("connection_closed host=%s", self.host)

    def __enter__(self) -> LumixCamera:
        return self.connect()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _request_state(self, *, operation: str, heartbeat: bool = False) -> CameraState:
        response = self._transport.request(
            "getstate",
            operation=operation,
            heartbeat=heartbeat,
        )
        return self._parse_camera_state(response)

    def _read(self, operation: str, request: Callable[[], T]) -> T:
        """Execute an idempotent read with the configured retry policy.

        Only connection-type failures that are safe to repeat are retried.
        Camera writes use ``_write()`` instead and are deliberately sent once.
        """
        self._require_connected()
        for attempt in range(self.read_retries + 1):
            try:
                return request()
            except LumixConnectionError as exc:
                self._record_error(operation, exc, heartbeat=False, attempt=attempt + 1)
                retryable = exc.http_status is None or exc.http_status >= 500
                if not retryable or attempt >= self.read_retries:
                    raise
                LOGGER.warning(
                    "read_retry host=%s operation=%s attempt=%d/%d error=%s",
                    self.host,
                    operation,
                    attempt + 1,
                    self.read_retries + 1,
                    exc,
                )
                if self.read_retry_delay:
                    time.sleep(self.read_retry_delay)
        raise AssertionError("unreachable: _read loop must return or raise")

    def _read_info(
        self,
        info_type: str,
        parser: Callable[[_CgiResponse], T],
    ) -> T:
        operation = f"get_info_{info_type}"
        return self._read(
            operation,
            lambda: parser(
                self._transport.request(
                    "getinfo",
                    operation=operation,
                    params={"type": info_type},
                )
            ),
        )

    def _keepalive_worker(self) -> None:
        """Run periodic state reads until shutdown or confirmed connection loss.

        ``time.monotonic()`` is used for scheduling because elapsed-time logic
        should not be affected if the system clock is adjusted while the
        program is running.
        """
        next_due = time.monotonic() + self.keepalive_interval
        LOGGER.debug("keepalive_started host=%s", self.host)
        while True:
            delay = max(0.0, next_due - time.monotonic())
            if self._stop_event.wait(delay):
                break

            if not self._playmode_gate.acquire(blocking=False):
                # A media operation currently owns the camera mode. Deferring the
                # heartbeat avoids changing camera state mid-discovery while still
                # allowing ``close()`` to wake the worker promptly.
                if self._stop_event.wait(0.2):
                    break
                continue
            try:
                self._heartbeat_once()
            finally:
                self._playmode_gate.release()

            if self.connection_state is ConnectionState.CONNECTION_LOST:
                break
            if self._stop_event.is_set():
                break
            next_due += self.keepalive_interval
            now_monotonic = time.monotonic()
            if next_due <= now_monotonic:
                next_due = now_monotonic + self.keepalive_interval
        LOGGER.debug("keepalive_stopped host=%s", self.host)

    def _heartbeat_once(self) -> None:
        state: CameraState | None = None
        for attempt in range(1, self.keepalive_retries + 2):
            if self._stop_event.is_set():
                break
            try:
                state = self._request_state(
                    operation="heartbeat_getstate", heartbeat=True
                )
            except LumixError as exc:
                self._record_error(
                    "heartbeat_getstate",
                    exc,
                    heartbeat=True,
                    attempt=attempt,
                )
                LOGGER.warning(
                    "heartbeat_failed host=%s attempt=%d/%d error=%s",
                    self.host,
                    attempt,
                    self.keepalive_retries + 1,
                    exc,
                )
                if attempt > self.keepalive_retries:
                    occurred_at = datetime.now(timezone.utc)
                    with self._state_lock:
                        if self._connection_state is ConnectionState.CONNECTED:
                            self._connection_state = ConnectionState.CONNECTION_LOST
                    LOGGER.error(
                        "connection_lost host=%s timestamp=%s cause=%s",
                        self.host,
                        occurred_at.isoformat(timespec="milliseconds"),
                        exc,
                    )
                    return
                if self._stop_event.wait(self.keepalive_retry_delay):
                    break
            else:
                with self._state_lock:
                    self._camera_state = state
                    self._last_heartbeat_at = state.received_at
                LOGGER.debug(
                    "heartbeat_ok host=%s timestamp=%s",
                    self.host,
                    state.received_at.isoformat(timespec="milliseconds"),
                )
                break

    def _require_connected(self) -> None:
        state = self.connection_state
        if state is ConnectionState.CONNECTION_LOST:
            failure = self.last_error
            raise LumixConnectionLostError(
                occurred_at=failure.occurred_at if failure else None,
                cause=failure.error if failure else None,
            )
        if state is not ConnectionState.CONNECTED:
            raise LumixNotConnectedError(
                f"Camera is not connected (state={state.value})"
            )

    def _record_error(
        self,
        operation: str,
        error: LumixError,
        *,
        heartbeat: bool,
        attempt: int | None = None,
    ) -> None:
        failure = FailureInfo(
            occurred_at=datetime.now(timezone.utc),
            operation=operation,
            error=error,
            heartbeat=heartbeat,
            attempt=attempt,
        )
        with self._state_lock:
            self._last_error = failure

    def _write(
        self,
        mode: str,
        operation: str,
        params: Mapping[str, str],
        *,
        csv_results: frozenset[str] | None = None,
    ) -> _CgiResponse:
        """Send one state-changing CGI command without automatic retries.

        Writes are intentionally treated differently from idempotent reads:
        repeating a command after an uncertain network failure could repeat a
        real camera action.
        """
        self._require_connected()
        try:
            return self._transport.request(
                mode,
                operation=operation,
                params=params,
                csv_results=csv_results,
            )
        except LumixError as exc:
            self._record_error(operation, exc, heartbeat=False, attempt=1)
            raise

    @staticmethod
    def _command_result(response: _CgiResponse) -> CommandResult:
        return CommandResult(
            operation=response.operation,
            result=response.result,
            raw_response=response.raw_response,
            http_status=response.http_status,
            duration_seconds=response.duration_seconds,
            received_at=response.received_at,
        )

    def _set_connection_state(self, state: ConnectionState) -> None:
        with self._state_lock:
            previous = self._connection_state
            self._connection_state = state
        if previous is not state:
            LOGGER.debug(
                "connection_state_changed host=%s previous=%s current=%s",
                self.host,
                previous.value,
                state.value,
            )

    def _stop_previous_worker(self) -> None:
        self._stop_event.set()
        thread = self._keepalive_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.timeout + self.keepalive_retry_delay + 1.0)
        self._keepalive_thread = None

    @staticmethod
    def _parse_access_info(response: _CgiResponse) -> AccessInfo:
        fields = response.csv_fields
        if fields is None:
            return AccessInfo("ok", None, None, None, response.raw_response)
        padded = fields + (None,) * (4 - len(fields))
        return AccessInfo(
            status=fields[0],
            camera_name=padded[1],
            control_mode=padded[2],
            security=padded[3],
            raw_response=response.raw_response,
        )

    @staticmethod
    def _parse_camera_state(response: _CgiResponse) -> CameraState:
        root = LumixCamera._require_xml(response)
        state_node = root.find("state")
        if state_node is None:
            raise LumixProtocolError(
                response.operation,
                "Missing state element in getstate response",
                raw_response=response.raw_response,
            )
        values = {
            child.tag: (child.text or "").strip()
            for child in state_node
        }
        return CameraState.from_values(values, response.received_at)

    @staticmethod
    def _parse_setting(response: _CgiResponse, name: str) -> SettingValue:
        root = LumixCamera._require_xml(response)
        setting_node = root.find("settingvalue")
        if setting_node is None or name not in setting_node.attrib:
            raise LumixProtocolError(
                response.operation,
                f"Missing {name!r} setting value",
                raw_response=response.raw_response,
            )
        return SettingValue(name, setting_node.attrib[name], response.received_at)

    @staticmethod
    def _parse_capabilities(response: _CgiResponse) -> CapabilityInfo:
        root = LumixCamera._require_xml(response)
        return CapabilityInfo(
            protocol_version=LumixCamera._node_text(root.find("comm_proto_ver")),
            model_name=LumixCamera._node_text(root.find("productinfo/modelname")),
            camera_commands=tuple(
                text
                for node in root.findall("camcmdlist/camcmd")
                if (text := LumixCamera._node_text(node)) is not None
            ),
            camera_specs=tuple(
                text
                for node in root.findall("camspeclist/camspec")
                if (text := LumixCamera._node_text(node)) is not None
            ),
            raw_response=response.raw_response,
            received_at=response.received_at,
        )

    @staticmethod
    def _parse_menu(response: _CgiResponse) -> MenuInfo:
        root = LumixCamera._require_xml(response)
        container = root.find("menuinfo")
        if container is None:
            container = root.find("menuset")
        if container is None:
            raise LumixProtocolError(
                response.operation,
                "Missing menuinfo or menuset element",
                raw_response=response.raw_response,
            )
        return MenuInfo(
            info_type=response.operation.removeprefix("get_info_"),
            model=container.get("model"),
            version=container.get("version"),
            date=container.get("date"),
            items=tuple(LumixCamera._parse_menu_element(node) for node in container),
            raw_response=response.raw_response,
            received_at=response.received_at,
        )

    @staticmethod
    def _parse_menu_element(node: ET.Element) -> MenuItem:
        attributes = {"tag": node.tag, **node.attrib}
        return MenuItem.from_values(
            node.get("id"),
            attributes,
            tuple(LumixCamera._parse_menu_element(child) for child in node),
        )

    @staticmethod
    def _parse_lens(response: _CgiResponse) -> LensInfo:
        fields = response.csv_fields
        if fields is None or len(fields) < 9:
            raise LumixProtocolError(
                response.operation,
                "Invalid lens information response",
                raw_response=response.raw_response,
            )
        closed = parse_fraction_256(fields[1])
        opened = parse_fraction_256(fields[2])
        return LensInfo(
            closed_aperture=LumixCamera._aperture_from_raw(closed),
            open_aperture=LumixCamera._aperture_from_raw(opened),
            maximum_shutter_raw=fields[3] or None,
            minimum_shutter_raw=fields[4] or None,
            has_power_zoom=fields[6] == "on",
            maximum_zoom=_optional_int(fields[7]),
            minimum_zoom=_optional_int(fields[8]),
            raw_fields=fields,
            raw_response=response.raw_response,
            received_at=response.received_at,
        )

    @staticmethod
    def _validate_thousandths(value: int, name: str) -> None:
        if isinstance(value, bool):
            raise TypeError(f"{name} must be an integer, not bool")
        if not isinstance(value, int):
            raise TypeError(f"{name} must be an integer")
        if not 0 <= value <= 1000:
            raise ValueError(f"{name} must be between 0 and 1000")

    @staticmethod
    def _require_xml(response: _CgiResponse) -> ET.Element:
        if response.root is None:
            raise LumixProtocolError(
                response.operation,
                f"Expected XML response for {response.operation}",
                raw_response=response.raw_response,
            )
        return response.root

    @staticmethod
    def _node_text(node: ET.Element | None) -> str | None:
        if node is None:
            return None
        value = (node.text or "").strip()
        return value or None

    @staticmethod
    def _aperture_from_raw(numerator: int | None) -> float | None:
        if numerator is None:
            return None
        return round(2 ** (numerator / 512), 1)
