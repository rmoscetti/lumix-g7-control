"""
Lumix G7 Vision — Camera control tests

Exercises the public camera-control path without contacting real hardware.
HTTP traffic is simulated through a lightweight ``requests.Session`` fake so
the tests can verify connection lifecycle, Panasonic CGI commands, setting
validation, focus control, capture semantics, retries, keepalive behavior, and
error propagation deterministically.

Media enumeration and download behavior are tested separately. This file
focuses on operations that belong to the camera-control interface itself.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import threading
import time
import unittest
from collections.abc import Callable
from unittest.mock import Mock

import requests

from lumix_g7 import (
    ApertureSetting,
    CapabilityInfo,
    ConnectionState,
    FocusPosition,
    IsoSetting,
    LensInfo,
    LumixCamera,
    LumixCameraError,
    LumixCaptureUncertainError,
    LumixConnectionError,
    LumixConnectionLostError,
    LumixNotConnectedError,
    LumixProtocolError,
    LumixTimeoutError,
    MenuInfo,
    PictureQualitySetting,
    SettingValue,
    ShutterSpeedSetting,
)

OK_XML = '<?xml version="1.0"?><camrply><result>ok</result></camrply>'
STATE_XML = (
    '<?xml version="1.0"?><camrply><result>ok</result><state>'
    '<cammode>rec</cammode><batt>2/3</batt><sd_access>off</sd_access>'
    '</state></camrply>'
)
CAPABILITY_XML = (
    '<camrply><result>ok</result><comm_proto_ver>2.0</comm_proto_ver>'
    '<productinfo><modelname>DMC-G7</modelname></productinfo>'
    '<camcmdlist><camcmd>poweroff</camcmd><camcmd>tele-fast</camcmd></camcmdlist>'
    '<camspeclist><camspec>touch_command_auto</camspec></camspeclist>'
    '</camrply>'
)
CURRENT_MENU_XML = (
    '<camrply><result>ok</result><menuinfo model="DMC-G7" version="2.0">'
    '<photosettings><item id="menu_item_id_quality" enable="yes" '
    'value="raw_fine" /></photosettings></menuinfo></camrply>'
)
ALL_MENU_XML = (
    '<camrply><result>ok</result><menuset model="DMC-G7" version="2.0" '
    'date="20150501"><photosettings><menu>'
    '<item id="menu_item_id_quality" cmd_type="quality"><group>'
    '<item id="menu_item_id_quality_raw" cmd_value="raw" />'
    '</group></item></menu></photosettings></menuset></camrply>'
)


def make_response(body: str, *, status: int = 200) -> requests.Response:
    """Build a minimal ``requests.Response`` suitable for CGI unit tests."""
    response = requests.Response()
    response.status_code = status
    response.url = "http://camera/cam.cgi"
    response.encoding = "utf-8"
    response._content = body.encode()
    return response


class FakeSession:
    """Deterministic stand-in for ``requests.Session`` used by control tests.

    Responses or exceptions are consumed in sequence, while every request's
    query parameters are recorded for later assertions. A lock keeps the fake
    safe for tests that deliberately exercise concurrent camera operations.
    """

    def __init__(
        self,
        responses: list[requests.Response | BaseException] | None = None,
        fallback: requests.Response | BaseException | None = None,
        on_get: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self.trust_env = True
        self.responses = list(responses or [])
        self.fallback = fallback
        self.on_get = on_get
        self.calls: list[dict[str, str]] = []
        self.closed = False
        self.close_count = 0
        self._lock = threading.Lock()

    def get(
        self, url: str, *, params: dict[str, str], timeout: float
    ) -> requests.Response:
        del url, timeout
        with self._lock:
            self.calls.append(dict(params))
            outcome = self.responses.pop(0) if self.responses else self.fallback
        if self.on_get:
            self.on_get(params)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            raise AssertionError(f"No fake response for {params}")
        return outcome

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


def camera_for(
    session: FakeSession,
    *,
    keepalive_interval: float = 60.0,
    keepalive_retries: int = 2,
    keepalive_retry_delay: float = 0.01,
    read_retries: int = 2,
    read_retry_delay: float = 0,
) -> LumixCamera:
    """Create a ``LumixCamera`` wired entirely to the supplied fake session."""
    return LumixCamera(
        "camera",
        timeout=0.2,
        access_delay=0,
        keepalive_interval=keepalive_interval,
        keepalive_retries=keepalive_retries,
        keepalive_retry_delay=keepalive_retry_delay,
        read_retries=read_retries,
        read_retry_delay=read_retry_delay,
        _session_factory=lambda: session,
    )


def connected_session(access_body: str = "ok,G7-3D8027,remote,encrypted") -> FakeSession:
    """Return a fake session containing the normal successful connect handshake."""
    return FakeSession(
        responses=[
            make_response(access_body),
            make_response(OK_XML),
            make_response(STATE_XML),
        ],
        fallback=make_response(STATE_XML),
    )


def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> bool:
    """Poll a test condition until it becomes true or the timeout expires.

    Short polling avoids fixed long sleeps in concurrency and keepalive tests,
    making them faster while still allowing background threads to run.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class LumixCameraTests(unittest.TestCase):
    """Regression tests for the public control behavior of ``LumixCamera``."""

    # Connection lifecycle and state validation
    def test_connect_uses_verified_g7_sequence_and_parses_xml_state(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)

        result = camera.connect()

        self.assertIs(result, camera)
        self.assertEqual(camera.connection_state, ConnectionState.CONNECTED)
        self.assertTrue(camera.is_connected)
        self.assertTrue(camera.keepalive_active)
        self.assertEqual(camera.cached_state.camera_mode, "rec")
        self.assertEqual(camera.cached_state["batt"], "2/3")
        self.assertEqual(
            session.calls[:3],
            [
                {
                    "mode": "accctrl",
                    "type": "req_acc",
                    "value": "0",
                    "value2": "Lumix Link Desktop",
                },
                {"mode": "camcmd", "value": "recmode"},
                {"mode": "getstate"},
            ],
        )

    def test_req_acc_parses_both_verified_g7_csv_statuses(self) -> None:
        cases = (
            ("ok_under_research,G7-3D8027,remote,open", "ok_under_research", "open"),
            ("ok,G7-3D8027,remote,encrypted", "ok", "encrypted"),
        )
        for body, status, security in cases:
            with self.subTest(status=status):
                camera = camera_for(connected_session(body))
                try:
                    camera.connect()
                    self.assertEqual(camera.access_info.status, status)
                    self.assertEqual(camera.access_info.camera_name, "G7-3D8027")
                    self.assertEqual(camera.access_info.control_mode, "remote")
                    self.assertEqual(camera.access_info.security, security)
                    self.assertEqual(camera.access_info.raw_response, body)
                finally:
                    camera.close()

    def test_connect_rejects_getstate_without_rec_mode(self) -> None:
        wrong_mode = STATE_XML.replace("<cammode>rec</cammode>", "<cammode>play</cammode>")
        session = FakeSession(
            responses=[
                make_response("ok,G7,remote,encrypted"),
                make_response(OK_XML),
                make_response(wrong_mode),
            ]
        )
        camera = camera_for(session)

        with self.assertRaises(LumixProtocolError):
            camera.connect()

        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)
        self.assertFalse(camera.keepalive_active)
        self.assertTrue(session.closed)

    def test_keepalive_does_not_start_before_connect_validation(self) -> None:
        validation_started = threading.Event()
        release_validation = threading.Event()

        def block_initial_state(params: dict[str, str]) -> None:
            if params["mode"] == "getstate":
                validation_started.set()
                release_validation.wait(1.0)

        session = connected_session()
        session.on_get = block_initial_state
        camera = camera_for(session)
        thread = threading.Thread(target=camera.connect)
        thread.start()
        self.assertTrue(validation_started.wait(1.0))

        self.assertEqual(camera.connection_state, ConnectionState.CONNECTING)
        self.assertFalse(camera.keepalive_active)

        release_validation.set()
        thread.join(timeout=1.0)
        self.addCleanup(camera.close)
        self.assertFalse(thread.is_alive())
        self.assertTrue(camera.keepalive_active)

    def test_explicit_get_state_is_distinct_from_heartbeat(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        state = camera.get_state()

        self.assertEqual(state.camera_mode, "rec")
        self.assertEqual(session.calls[-1], {"mode": "getstate"})
        self.assertIsNone(camera.last_heartbeat_at)

    # Read-only protocol information and typed setting models
    def test_generic_and_typed_setting_readers(self) -> None:
        setting_bodies = [
            '<camrply><result>ok</result><settingvalue afmode="1area" /></camrply>',
            '<camrply><result>ok</result><settingvalue iso="auto" /></camrply>',
            '<camrply><result>ok</result><settingvalue shtrspeed="2560/256" /></camrply>',
            '<camrply><result>ok</result><settingvalue focal="1024/256" /></camrply>',
            '<camrply><result>ok</result><settingvalue quality="raw_fine" /></camrply>',
        ]
        session = connected_session()
        session.fallback = None
        session.responses.extend(make_response(body) for body in setting_bodies)
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        generic = camera.get_setting("afmode")
        iso = camera.get_iso()
        shutter = camera.get_shutter_speed()
        aperture = camera.get_aperture()
        quality = camera.get_picture_quality()

        self.assertIsInstance(generic, SettingValue)
        self.assertEqual((generic.name, generic.raw_value), ("afmode", "1area"))
        self.assertIsInstance(iso, IsoSetting)
        self.assertTrue(iso.automatic)
        self.assertIsNone(iso.iso)
        self.assertIsInstance(shutter, ShutterSpeedSetting)
        self.assertEqual(shutter.display_value, "1000")
        self.assertEqual(shutter.seconds, 0.001)
        self.assertFalse(shutter.bulb)
        self.assertIsInstance(aperture, ApertureSetting)
        self.assertEqual(aperture.f_number, 4.0)
        self.assertIsInstance(quality, PictureQualitySetting)
        self.assertTrue(quality.includes_raw)
        self.assertTrue(quality.includes_jpeg)
        self.assertEqual(quality.jpeg_quality, "fine")
        self.assertEqual(
            session.calls[-5:],
            [
                {"mode": "getsetting", "type": "afmode"},
                {"mode": "getsetting", "type": "iso"},
                {"mode": "getsetting", "type": "shtrspeed"},
                {"mode": "getsetting", "type": "focal"},
                {"mode": "getsetting", "type": "quality"},
            ],
        )

    def test_capability_and_menu_readers_preserve_protocol_data(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                make_response(CAPABILITY_XML),
                make_response(CURRENT_MENU_XML),
                make_response(ALL_MENU_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        capability = camera.get_capabilities()
        current_menu = camera.get_current_menu()
        all_menu = camera.get_all_menu()

        self.assertIsInstance(capability, CapabilityInfo)
        self.assertEqual(capability.protocol_version, "2.0")
        self.assertEqual(capability.model_name, "DMC-G7")
        self.assertTrue(capability.supports_command("poweroff"))
        self.assertTrue(capability.supports_spec("touch_command_auto"))
        self.assertIsInstance(current_menu, MenuInfo)
        current_quality = current_menu.find("menu_item_id_quality")
        self.assertEqual(current_quality.attributes["value"], "raw_fine")
        self.assertEqual(current_quality.attributes["tag"], "item")
        self.assertEqual(current_menu.info_type, "curmenu")
        self.assertEqual(all_menu.date, "20150501")
        raw_item = all_menu.find("menu_item_id_quality_raw")
        self.assertEqual(raw_item.attributes["cmd_value"], "raw")

    def test_lens_info_parses_csv_fields(self) -> None:
        lens_csv = (
            "ok,2048/256,1024/256,3328/256,-1536/256,0,on,100,1,0,0,0"
        )
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(lens_csv))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        lens = camera.get_lens_info()

        self.assertIsInstance(lens, LensInfo)
        self.assertEqual(lens.closed_aperture, 16.0)
        self.assertEqual(lens.open_aperture, 4.0)
        self.assertEqual(lens.maximum_shutter_raw, "3328/256")
        self.assertEqual(lens.minimum_shutter_raw, "-1536/256")
        self.assertTrue(lens.has_power_zoom)
        self.assertEqual((lens.maximum_zoom, lens.minimum_zoom), (100, 1))
        self.assertEqual(session.calls[-1], {"mode": "getinfo", "type": "lens"})

    # Autofocus command semantics
    def test_one_shot_autofocus_uses_verified_command_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.trigger_one_shot_autofocus()

        self.assertEqual(result.operation, "trigger_one_shot_autofocus")
        self.assertEqual(result.result, "ok")
        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.raw_response, OK_XML)
        self.assertEqual(
            session.calls[-1],
            {"mode": "camcmd", "value": "oneshot_af"},
        )

    def test_one_shot_autofocus_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous physical result"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.trigger_one_shot_autofocus()

        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "oneshot_af"}),
            1,
        )
        self.assertEqual(camera.last_error.operation, "trigger_one_shot_autofocus")
        self.assertEqual(camera.last_error.attempt, 1)

    # ISO validation, canonicalization, and write semantics
    def test_set_iso_sends_declared_setting_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_iso(1600)

        self.assertEqual(result.operation, "set_iso")
        self.assertEqual(result.result, "ok")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "iso", "value": "1600"})

    def test_set_iso_accepts_auto_only(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        camera.set_iso("auto")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "iso", "value": "auto"})

        for value in ("i_iso", 100, 125, 160):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_iso(value)

    def test_set_iso_accepts_numeric_strings(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        camera.set_iso("800")

        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "iso", "value": "800"})

    def test_set_iso_canonicalizes_numeric_strings_before_write(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(make_response(OK_XML) for _ in range(3))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        for value, expected in [("0800", "800"), ("+800", "800"), (" 800 ", "800")]:
            with self.subTest(value=value):
                camera.set_iso(value)
                self.assertEqual(
                    session.calls[-1],
                    {"mode": "setsetting", "type": "iso", "value": expected},
                )

    def test_set_iso_canonicalized_write_is_sent_single_time(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        camera.set_iso("0800")

        self.assertEqual(session.calls, [{"mode": "setsetting", "type": "iso", "value": "800"}])

    def test_set_iso_rejects_forms_not_in_declared_set_after_int_parse(self) -> None:
        camera = camera_for(connected_session())

        for value in ("0810", "+100", " 99 ", "1300"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_iso(value)

    def test_set_iso_rejects_undeclared_values(self) -> None:
        camera = camera_for(connected_session())

        for value in (99, 1300, 9999, "foo", "1300"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_iso(value)

        with self.assertRaises(TypeError):
            camera.set_iso(800.0)

    def test_set_iso_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_iso(400)

        self.assertEqual(session.calls.count({"mode": "setsetting", "type": "iso", "value": "400"}), 1)
        self.assertEqual(camera.last_error.operation, "set_iso")
        self.assertEqual(camera.last_error.attempt, 1)

    def test_iso_declared_set_matches_g7_allmenu(self) -> None:
        from lumix_g7 import ISO_AUTO_VALUES, ISO_SENSITIVITIES

        self.assertEqual(
            sorted(ISO_SENSITIVITIES),
            [
                200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000,
                2500, 3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000,
                20000, 25600,
            ],
        )
        self.assertEqual(ISO_AUTO_VALUES, {"auto"})

    def test_set_iso_rejects_values_camera_would_snap_or_ignore(self) -> None:
        camera = camera_for(connected_session())

        for value in (100, 125, 160, "100", "i_iso"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_iso(value)

    # Shutter-speed protocol mapping and verified camera limits
    def test_set_shutter_speed_sends_declared_raw_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_shutter_speed("125")

        self.assertEqual(result.operation, "set_shutter_speed")
        self.assertEqual(result.result, "ok")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "shtrspeed", "value": "1792/256"})

    def test_set_shutter_speed_accepts_display_and_raw_forms(self) -> None:
        for value, expected in [
            ("1000", "2560/256"),
            ("4000", "3072/256"),
            ("1.3s", "-85/256"),
            ("2s", "-256/256"),
            ("50s", "-1536/256"),
            ("2560/256", "2560/256"),
            ("0/256", "0/256"),
        ]:
            with self.subTest(value=value):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(OK_XML))
                camera = camera_for(session)
                try:
                    camera.connect()
                    camera.set_shutter_speed(value)
                    self.assertEqual(
                        session.calls[-1],
                        {"mode": "setsetting", "type": "shtrspeed", "value": expected},
                    )
                finally:
                    camera.close()

    def test_set_shutter_speed_rejects_non_string_values(self) -> None:
        camera = camera_for(connected_session())

        for value in (60, 2560, 2.0, None):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    camera.set_shutter_speed(value)

    def test_set_shutter_speed_rejects_unknown_values(self) -> None:
        camera = camera_for(connected_session())

        for value in ("999", "1/100", "2.0s", "60s", "1/1000", "auto"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_shutter_speed(value)

    def test_set_shutter_speed_rejects_values_camera_does_not_apply(self) -> None:
        camera = camera_for(connected_session())

        for value in (
            "5000", "6400", "8000", "10000", "13000", "16000",
            "3158/256", "3243/256", "3328/256", "3414/256", "3499/256",
            "3584/256", "B", "16384/256",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_shutter_speed(value)

    def test_get_shutter_speed_normalizes_unsigned_long_readbacks(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(
            make_response(
                '<?xml version="1.0" encoding="UTF-8"?>\r\n'
                "<camrply><result>ok</result>"
                '<settingvalue shtrspeed="65280/256"></settingvalue></camrply>'
            )
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        setting = camera.get_shutter_speed()

        self.assertEqual(setting.raw_value, "-256/256")
        self.assertEqual(setting.display_value, "2s")
        self.assertEqual(setting.seconds, 2.0)
        self.assertFalse(setting.bulb)

    def test_set_shutter_speed_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_shutter_speed("4000")

        self.assertEqual(session.calls.count({"mode": "setsetting", "type": "shtrspeed", "value": "3072/256"}), 1)
        self.assertEqual(camera.last_error.operation, "set_shutter_speed")
        self.assertEqual(camera.last_error.attempt, 1)

    # Aperture protocol forms and write validation
    def test_set_aperture_sends_declared_key_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_aperture("8")

        self.assertEqual(result.operation, "set_aperture")
        self.assertEqual(result.result, "ok")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "focal", "value": "1536/256"})

    def test_set_aperture_accepts_all_input_forms(self) -> None:
        for value, expected in [
            ("5.6", "1280/256"),
            (1536, "1536/256"),
            ("1536", "1536/256"),
            ("1536/256", "1536/256"),
            ("2.0", "512/256"),
            ("22", "2304/256"),
        ]:
            with self.subTest(value=value):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(OK_XML))
                camera = camera_for(session)
                try:
                    camera.connect()
                    camera.set_aperture(value)
                    self.assertEqual(
                        session.calls[-1],
                        {"mode": "setsetting", "type": "focal", "value": expected},
                    )
                finally:
                    camera.close()

    def test_set_aperture_rejects_unknown_values(self) -> None:
        camera = camera_for(connected_session())

        for value in (100, 9999, "f/8", "3.0", "1.5", "1536/512", "auto"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_aperture(value)

    def test_set_aperture_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_aperture("8")

        self.assertEqual(session.calls.count({"mode": "setsetting", "type": "focal", "value": "1536/256"}), 1)
        self.assertEqual(camera.last_error.operation, "set_aperture")
        self.assertEqual(camera.last_error.attempt, 1)

    # Picture-quality values confirmed on the tested G7
    def test_set_picture_quality_sends_declared_value_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_picture_quality("raw_fine")

        self.assertEqual(result.operation, "set_picture_quality")
        self.assertEqual(result.result, "ok")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "quality", "value": "raw_fine"})

    def test_set_picture_quality_accepts_all_confirmed_values(self) -> None:
        for value in ("fine", "standard", "raw_fine", "raw_standard", "raw"):
            with self.subTest(value=value):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(OK_XML))
                camera = camera_for(session)
                try:
                    camera.connect()
                    camera.set_picture_quality(value)
                    self.assertEqual(
                        session.calls[-1],
                        {"mode": "setsetting", "type": "quality", "value": value},
                    )
                finally:
                    camera.close()

    def test_set_picture_quality_rejects_unknown_values(self) -> None:
        camera = camera_for(connected_session())

        for value in (
            "mpo_fine",
            "mpo_standard",
            "RAW",
            "rawfine",
            "jpeg_fine",
            "fine ",
            "",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_picture_quality(value)
        with self.assertRaises(TypeError):
            camera.set_picture_quality(123)

    def test_set_picture_quality_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_picture_quality("raw_fine")

        self.assertEqual(session.calls.count({"mode": "setsetting", "type": "quality", "value": "raw_fine"}), 1)
        self.assertEqual(camera.last_error.operation, "set_picture_quality")
        self.assertEqual(camera.last_error.attempt, 1)

    # White-balance presets and Kelvin two-step protocol
    def test_set_white_balance_sends_declared_preset_once(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_white_balance("cloudy")

        self.assertEqual(result.operation, "set_white_balance")
        self.assertEqual(result.result, "ok")
        self.assertEqual(session.calls[-1], {"mode": "setsetting", "type": "whitebalance", "value": "cloudy"})

    def test_set_white_balance_accepts_all_confirmed_presets(self) -> None:
        for value in ("auto", "daylight", "cloudy", "shade", "halogen", "flash"):
            with self.subTest(value=value):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(OK_XML))
                camera = camera_for(session)
                try:
                    camera.connect()
                    camera.set_white_balance(value)
                    self.assertEqual(
                        session.calls[-1],
                        {"mode": "setsetting", "type": "whitebalance", "value": value},
                    )
                finally:
                    camera.close()

    def test_set_white_balance_rejects_not_yet_supported_values(self) -> None:
        camera = camera_for(connected_session())

        for value in (
            "white_set1",
            "white_set2",
            "white_set3",
            "white_set4",
            "color_temp",
            "kelvin",
            "tungsten",
            "auto ",
            "",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    camera.set_white_balance(value)
        with self.assertRaises(TypeError):
            camera.set_white_balance(123)

    def test_set_white_balance_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_white_balance("cloudy")

        self.assertEqual(session.calls.count({"mode": "setsetting", "type": "whitebalance", "value": "cloudy"}), 1)
        self.assertEqual(camera.last_error.operation, "set_white_balance")
        self.assertEqual(camera.last_error.attempt, 1)

    def test_set_white_balance_temperature_sends_two_step_write(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.set_white_balance_temperature(5000)

        self.assertEqual(result.operation, "set_white_balance_temperature")
        self.assertEqual(result.result, "ok")
        self.assertEqual(
            session.calls[-2:],
            [
                {"mode": "setsetting", "type": "whitebalance", "value": "color_temp"},
                {"mode": "setsetting", "type": "whitebalance", "value": "color_temp", "value2": "5000"},
            ],
        )

    def test_set_white_balance_temperature_validates_range_and_step(self) -> None:
        camera = camera_for(connected_session())

        for kelvin in (2400, 10100, 2501, 5500.0, "5000"):
            with self.subTest(kelvin=kelvin):
                with self.assertRaises((ValueError, TypeError)):
                    camera.set_white_balance_temperature(kelvin)

    def test_set_white_balance_temperature_accepts_boundaries_and_multiple(self) -> None:
        for kelvin in (2500, 5000, 10000, 3200, 9900):
            with self.subTest(kelvin=kelvin):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(OK_XML))
                session.responses.append(make_response(OK_XML))
                camera = camera_for(session)
                try:
                    camera.connect()
                    camera.set_white_balance_temperature(kelvin)
                    self.assertEqual(
                        session.calls[-1],
                        {"mode": "setsetting", "type": "whitebalance", "value": "color_temp", "value2": str(kelvin)},
                    )
                finally:
                    camera.close()

    def test_set_white_balance_temperature_never_retries_timeout(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous write"))
        session.responses.append(requests.Timeout("ambiguous write"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_white_balance_temperature(5000)

        self.assertEqual(
            session.calls.count({"mode": "setsetting", "type": "whitebalance", "value": "color_temp"}),
            1,
        )
        self.assertEqual(
            session.calls.count(
                {"mode": "setsetting", "type": "whitebalance", "value": "color_temp", "value2": "5000"}
            ),
            0,
        )
        self.assertEqual(camera.last_error.operation, "set_white_balance_temperature")
        self.assertEqual(camera.last_error.attempt, 1)

    # Capture is non-idempotent: uncertain outcomes must never be retried
    def test_capture_sends_exact_cgi_and_reports_ok(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        result = camera.capture()

        self.assertEqual(result.operation, "capture")
        self.assertEqual(result.result, "ok")
        self.assertEqual(
            session.calls[-1], {"mode": "camcmd", "value": "capture"}
        )

    def test_capture_never_retries_timeout_and_reports_uncertain(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(requests.Timeout("ambiguous shutter"))
        session.responses.append(requests.Timeout("ambiguous shutter"))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixCaptureUncertainError) as raised:
            camera.capture()

        self.assertIsInstance(raised.exception.cause, LumixTimeoutError)
        self.assertIn("outcome on the camera is unknown", str(raised.exception))
        self.assertIn("do not retry", str(raised.exception))
        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "capture"}), 1
        )
        self.assertEqual(camera.last_error.operation, "capture")
        self.assertEqual(camera.last_error.attempt, 1)
        self.assertIsInstance(camera.last_error.error, LumixTimeoutError)
        self.assertIs(camera.last_error.error, raised.exception.cause)

    def test_capture_serializes_with_other_requests_on_the_transport(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                make_response(OK_XML),
                make_response(STATE_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        gate = threading.Event()
        state_completed: list[tuple[str, str]] = []

        def on_capture(params: dict[str, str]) -> None:
            if params.get("value") != "capture":
                return

            def concurrent_state_read() -> None:
                state = camera.get_state()
                state_completed.append(("state_during_capture", state.camera_mode))

            threading.Thread(target=concurrent_state_read, daemon=True).start()
            time.sleep(0.1)
            gate.set()

        session.on_get = on_capture
        result = camera.capture()
        gate.wait(timeout=1.0)
        self.assertEqual(result.result, "ok")
        self.assertEqual(
            state_completed,
            [],
            "the state read must be blocked while capture holds the transport",
        )
        time.sleep(0.2)
        self.assertEqual(
            state_completed,
            [("state_during_capture", "rec")],
        )
        self.assertEqual(
            session.calls[-2:],
            [
                {"mode": "camcmd", "value": "capture"},
                {"mode": "getstate"},
            ],
        )
        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "capture"}), 1
        )

    def test_capture_propagates_panasonic_error_without_retry(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(
            make_response('<?xml version="1.0"?><camrply><result>err_reject</result></camrply>')
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixCameraError) as raised:
            camera.capture()

        self.assertEqual(raised.exception.result, "err_reject")
        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "capture"}), 1
        )
        self.assertEqual(camera.last_error.operation, "capture")
        self.assertEqual(camera.last_error.attempt, 1)

    def test_capture_unparseable_response_is_uncertain(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response("not xml"))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixCaptureUncertainError) as raised:
            camera.capture()

        self.assertIsInstance(raised.exception.cause, LumixProtocolError)
        self.assertEqual(raised.exception.raw_response, "not xml")
        self.assertIn("outcome on the camera is unknown", str(raised.exception))
        self.assertIn("do not retry", str(raised.exception))
        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "capture"}), 1
        )
        self.assertEqual(camera.last_error.operation, "capture")
        self.assertEqual(camera.last_error.attempt, 1)
        self.assertIsInstance(camera.last_error.error, LumixProtocolError)
        self.assertIs(camera.last_error.error, raised.exception.cause)

    def test_capture_missing_result_is_uncertain(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response("<camrply></camrply>"))
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixCaptureUncertainError) as raised:
            camera.capture()

        self.assertIsInstance(raised.exception.cause, LumixProtocolError)
        self.assertEqual(
            raised.exception.raw_response, "<camrply></camrply>"
        )
        self.assertEqual(
            session.calls.count({"mode": "camcmd", "value": "capture"}), 1
        )
        self.assertEqual(camera.last_error.operation, "capture")
        self.assertEqual(camera.last_error.attempt, 1)

    def test_capture_closes_session_correctly(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response(OK_XML))
        camera = camera_for(session)
        camera.connect()

        result = camera.capture()

        self.assertEqual(result.result, "ok")
        camera.close()
        self.assertTrue(session.closed)
        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)
        with self.assertRaises(LumixNotConnectedError):
            camera.capture()

    def test_get_aperture_prefers_nominal_table_and_math_fallback(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            make_response(body)
            for body in (
                '<?xml version="1.0" encoding="UTF-8"?>\r\n'
                "<camrply><result>ok</result>"
                '<settingvalue focal="1280/256"></settingvalue></camrply>',
                '<?xml version="1.0" encoding="UTF-8"?>\r\n'
                "<camrply><result>ok</result>"
                '<settingvalue focal="1042/256"></settingvalue></camrply>',
            )
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        nominal = camera.get_aperture()
        fallback = camera.get_aperture()

        self.assertEqual(nominal.f_number, 5.6)
        self.assertEqual(fallback.f_number, 4.1)

    # AF-area placement through the Panasonic touch-trace gesture
    def test_set_focus_position_sends_trace_gesture_and_parses_confirmed_position(
        self,
    ) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                make_response("ok,0,0"),
                make_response("ok,703,721"),
                make_response("ok,703,721"),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        position = camera.set_focus_position(750, 750)

        self.assertIsInstance(position, FocusPosition)
        self.assertEqual((position.x, position.y), (750, 750))
        self.assertEqual((position.confirmed_x, position.confirmed_y), (703, 721))
        self.assertEqual(position.raw_response, "ok,703,721")
        self.assertEqual(
            session.calls[-3:],
            [
                {
                    "mode": "camctrl",
                    "type": "touch_trace",
                    "value": "start",
                    "value2": "750/750",
                },
                {
                    "mode": "camctrl",
                    "type": "touch_trace",
                    "value": "continue",
                    "value2": "750/750",
                },
                {
                    "mode": "camctrl",
                    "type": "touch_trace",
                    "value": "stop",
                    "value2": "750/750",
                },
            ],
        )

    def test_set_focus_position_keeps_echoed_position_when_stop_lacks_it(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                make_response("ok,703,721"),
                make_response("ok,703,721"),
                make_response(OK_XML),
            ]
        )
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()

        position = camera.set_focus_position(750, 750)

        self.assertEqual((position.confirmed_x, position.confirmed_y), (703, 721))

    def test_set_focus_position_rejects_out_of_range_coordinates(self) -> None:
        camera = camera_for(connected_session())

        for bad_x, bad_y in ((1001, 500), (-1, 500), (500, 1001), (500, -1)):
            with self.subTest(x=bad_x, y=bad_y):
                with self.assertRaises(ValueError):
                    camera.set_focus_position(bad_x, bad_y)

        with self.assertRaises(TypeError):
            camera.set_focus_position(0.5, 500)

    def test_set_focus_position_rejects_bool_coordinates_without_requests(self) -> None:
        session = connected_session()
        camera = camera_for(session)
        self.addCleanup(camera.close)
        camera.connect()
        session.calls.clear()

        for x, y in ((True, 500), (500, False)):
            with self.subTest(x=x, y=y):
                with self.assertRaises(TypeError):
                    camera.set_focus_position(x, y)

        self.assertEqual(session.calls, [])

    def test_set_focus_position_never_retries_mid_gesture(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                make_response("ok,0,0"),
                requests.Timeout("ambiguous physical result"),
            ]
        )
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixTimeoutError):
            camera.set_focus_position(750, 500)

        self.assertEqual(
            session.calls.count(
                {
                    "mode": "camctrl",
                    "type": "touch_trace",
                    "value": "start",
                    "value2": "750/500",
                }
            ),
            1,
        )
        self.assertEqual(
            session.calls.count(
                {
                    "mode": "camctrl",
                    "type": "touch_trace",
                    "value": "continue",
                    "value2": "750/500",
                }
            ),
            1,
        )
        self.assertEqual(camera.last_error.operation, "set_focus_position_continue")
        self.assertEqual(camera.last_error.attempt, 1)

    # Read retry policy, keepalive, error translation, and shutdown behavior
    def test_idempotent_read_retries_transient_http_failure(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.extend(
            [
                requests.Timeout("temporary"),
                make_response(
                    '<camrply><result>ok</result><settingvalue iso="400" /></camrply>'
                ),
            ]
        )
        camera = camera_for(session, read_retries=1)
        self.addCleanup(camera.close)
        camera.connect()

        iso = camera.get_iso()

        self.assertEqual(iso.iso, 400)
        self.assertFalse(iso.automatic)
        self.assertEqual(session.calls[-2:], [{"mode": "getsetting", "type": "iso"}] * 2)
        self.assertIsInstance(camera.last_error.error, LumixTimeoutError)
        self.assertEqual(camera.last_error.attempt, 1)

    def test_read_does_not_retry_protocol_or_camera_errors(self) -> None:
        cases = (
            ("not xml", LumixProtocolError),
            (
                '<camrply><result>err_busy</result></camrply>',
                LumixCameraError,
            ),
        )
        for body, error_type in cases:
            with self.subTest(error_type=error_type.__name__):
                session = connected_session()
                session.fallback = None
                session.responses.append(make_response(body))
                camera = camera_for(session, read_retries=2)
                try:
                    camera.connect()
                    with self.assertRaises(error_type):
                        camera.get_iso()
                    self.assertEqual(
                        session.calls.count({"mode": "getsetting", "type": "iso"}),
                        1,
                    )
                finally:
                    camera.close()

    def test_read_does_not_retry_http_client_error(self) -> None:
        session = connected_session()
        session.fallback = None
        session.responses.append(make_response("missing", status=404))
        camera = camera_for(session, read_retries=2)
        self.addCleanup(camera.close)
        camera.connect()

        with self.assertRaises(LumixConnectionError) as raised:
            camera.get_iso()

        self.assertEqual(raised.exception.http_status, 404)
        self.assertEqual(
            session.calls.count({"mode": "getsetting", "type": "iso"}),
            1,
        )

    def test_keepalive_starts_automatically_and_records_success(self) -> None:
        session = connected_session()
        camera = camera_for(session, keepalive_interval=0.02)
        self.addCleanup(camera.close)

        camera.connect()

        self.assertTrue(wait_until(lambda: camera.last_heartbeat_at is not None))
        self.assertTrue(camera.keepalive_active)
        self.assertGreaterEqual(len(session.calls), 4)

    def test_close_wakes_worker_immediately_and_is_idempotent(self) -> None:
        session = connected_session()
        camera = camera_for(session, keepalive_interval=10.0)
        camera.connect()

        started = time.monotonic()
        camera.close()
        camera.close()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.5)
        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)
        self.assertFalse(camera.keepalive_active)
        # Closing twice must remain safe; both internally owned clients may
        # close the shared fake session independently.
        self.assertEqual(session.close_count, 2)

    def test_context_manager_connects_and_closes(self) -> None:
        session = connected_session()
        camera = camera_for(session)

        with camera as connected:
            self.assertIs(connected, camera)
            self.assertTrue(camera.is_connected)

        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)
        self.assertTrue(session.closed)

    def test_all_http_requests_are_serialized(self) -> None:
        active = 0
        maximum_active = 0
        counter_lock = threading.Lock()

        def observe_request(params: dict[str, str]) -> None:
            nonlocal active, maximum_active
            if params["mode"] != "getstate":
                return
            with counter_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.03)
            with counter_lock:
                active -= 1

        session = connected_session()
        session.on_get = observe_request
        camera = camera_for(session, keepalive_interval=0.01)
        self.addCleanup(camera.close)
        camera.connect()

        threads = [threading.Thread(target=camera.get_state) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1.0)

        self.assertTrue(wait_until(lambda: camera.last_heartbeat_at is not None))
        self.assertEqual(maximum_active, 1)

    def test_timeout_has_specific_exception(self) -> None:
        session = FakeSession(responses=[requests.Timeout("simulated")])
        camera = camera_for(session)

        with self.assertRaises(LumixTimeoutError) as raised:
            camera.connect()

        self.assertEqual(raised.exception.operation, "req_acc")
        self.assertIsInstance(raised.exception.cause, requests.Timeout)
        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)

    def test_network_failure_has_connection_exception(self) -> None:
        session = FakeSession(
            responses=[requests.ConnectionError("camera unreachable")]
        )
        camera = camera_for(session)

        with self.assertRaises(LumixConnectionError) as raised:
            camera.connect()

        self.assertNotIsInstance(raised.exception, LumixTimeoutError)
        self.assertEqual(raised.exception.operation, "req_acc")
        self.assertIsInstance(raised.exception.cause, requests.ConnectionError)

    def test_keyboard_interrupt_during_connect_cleans_up(self) -> None:
        session = FakeSession(responses=[KeyboardInterrupt()])
        camera = camera_for(session)

        with self.assertRaises(KeyboardInterrupt):
            camera.connect()

        self.assertEqual(camera.connection_state, ConnectionState.DISCONNECTED)
        self.assertFalse(camera.keepalive_active)
        self.assertTrue(session.closed)

    def test_panasonic_error_preserves_result_and_response(self) -> None:
        body = "<camrply><result>err_unsuitable_app</result></camrply>"
        session = FakeSession(responses=[make_response(body)])
        camera = camera_for(session)

        with self.assertRaises(LumixCameraError) as raised:
            camera.connect()

        self.assertEqual(raised.exception.result, "err_unsuitable_app")
        self.assertEqual(raised.exception.raw_response, body)

    def test_invalid_xml_has_protocol_exception(self) -> None:
        session = FakeSession(
            responses=[
                make_response("ok,G7,remote,encrypted"),
                make_response("not xml"),
            ]
        )
        camera = camera_for(session)

        with self.assertRaises(LumixProtocolError) as raised:
            camera.connect()

        self.assertEqual(raised.exception.operation, "recmode")
        self.assertEqual(raised.exception.raw_response, "not xml")

    def test_keepalive_retries_then_marks_connection_lost(self) -> None:
        session = FakeSession(
            responses=[
                make_response("ok,G7,remote,encrypted"),
                make_response(OK_XML),
                make_response(STATE_XML),
                requests.Timeout("first heartbeat timeout"),
                requests.Timeout("retry timeout"),
            ]
        )
        camera = camera_for(
            session,
            keepalive_interval=0.01,
            keepalive_retries=1,
            keepalive_retry_delay=0.01,
        )
        self.addCleanup(camera.close)
        camera.connect()

        self.assertTrue(
            wait_until(
                lambda: camera.connection_state is ConnectionState.CONNECTION_LOST
            )
        )
        self.assertTrue(wait_until(lambda: not camera.keepalive_active))
        self.assertIsInstance(camera.last_error.error, LumixTimeoutError)
        self.assertEqual(camera.last_error.attempt, 2)
        self.assertEqual(len(session.calls), 5)
        with self.assertRaises(LumixConnectionLostError):
            camera.get_state()

    def test_operation_requires_initialized_session(self) -> None:
        camera = camera_for(connected_session())

        with self.assertRaises(LumixNotConnectedError):
            camera.get_state()


if __name__ == "__main__":
    unittest.main()
