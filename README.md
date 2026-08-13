# lumix-g7

`lumix-g7` is an experimental Python library for controlling a Panasonic
Lumix DMC-G7 over Wi-Fi through the camera's `cam.cgi` interface.

The current API covers connection management, camera state, ISO, shutter
speed, aperture, picture quality, white balance, focus-area placement,
one-shot autofocus and single-photo capture.

The library was developed and tested on a **DMC-G7 running firmware D2.80**.
It is not affiliated with Panasonic. Other camera bodies and firmware
versions may behave differently.

## Scope of 0.1.0

Included:

- connect and close a remote-control session;
- background `getstate` keepalive;
- read camera state, capabilities, menus and lens information;
- set ISO, shutter speed, aperture, picture quality and white balance;
- set Kelvin white balance;
- place the AF area and run one-shot AF;
- trigger one photo.

Not included:

- video control;
- live-view streaming;
- file discovery or download;
- Bulb;
- custom white-balance slots and WB fine adjustment;
- MF-assist display control.

Some unsupported values are mentioned below when they are useful to know.
The documentation does not try to list every invalid input. It calls out
cases where the G7 advertises a value but clamps it, ignores it, or rejects
it in a way that could otherwise be misleading.

## Installation

The project uses [uv](https://docs.astral.sh/uv/):

```sh
uv sync
```

Python 3.11 or newer is required. The only runtime dependency is
`requests>=2.32,<3`.

## Network

The camera only needs to be reachable by IP. A direct connection to the
camera's Wi-Fi access point works, but is not required.

The default host used by the library is `192.168.54.1`:

```python
from lumix_g7 import LumixCamera

camera = LumixCamera("192.168.54.1")
```

Requests are plain HTTP to `http://<host>/cam.cgi`. The HTTP session ignores
proxy environment variables (`trust_env=False`).

`connect()` sends the Panasonic remote-control sequence `req_acc`,
`recmode`, then `getstate`. `recmode` is the camera's remote operational
mode; it is not the physical exposure-dial M mode.

The exposure tests for this project were performed with the camera dial on
**M**.

## Quick start

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode, state.battery)

    camera.set_iso(800)
    camera.set_shutter_speed("60")
    camera.set_picture_quality("fine")
```

Using the context manager is recommended. `__enter__()` calls `connect()`
and `__exit__()` calls `close()`.

## Connection and session state

```python
camera = LumixCamera(
    "192.168.54.1",
    timeout=5.0,
    keepalive_interval=10.0,
    keepalive_retries=2,
    keepalive_retry_delay=2.0,
    read_retries=2,
    read_retry_delay=0.2,
    access_delay=2.0,
    device_id="0",
    device_name="Lumix Link Desktop",
)
```

| Member | Meaning |
|---|---|
| `connect()` | Opens the HTTP session, runs `req_acc` → `recmode` → `getstate`, checks `cammode=rec`, starts keepalive, and returns `self`. |
| `close()` | Stops keepalive and closes the HTTP session. |
| `connection_state` | `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `CONNECTION_LOST` or `CLOSING`. |
| `is_connected` | `True` while the session is in `CONNECTED`. |
| `keepalive_active` | Whether the keepalive thread is alive. |
| `last_heartbeat_at` | Time of the last successful keepalive `getstate`. |
| `access_info` | Parsed result of `req_acc`. |
| `cached_state` | Most recent `CameraState` seen by `get_state()` or keepalive. |
| `last_error` | Most recent recorded `FailureInfo`, or `None`. |

### Reads and writes

Read operations may retry connection-type failures according to
`read_retries`.

Write requests are never retried automatically. A high-level operation can
still contain more than one write: Kelvin white balance uses two requests,
and focus-area placement uses the three `touch_trace` stages.

For settings that have a corresponding getter, read the value back if you
need to know what the camera actually applied. `set_focus_position()`
already returns the coordinates confirmed by the camera.

Camera-setting setters return `CommandResult`:

| Attribute | Meaning |
|---|---|
| `operation` | Library operation name. |
| `result` | Panasonic result, normally `"ok"`. |
| `raw_response` | Raw CGI response. |
| `http_status` | HTTP status code. |
| `duration_seconds` | Request duration. |
| `received_at` | UTC timestamp. |

`set_focus_position()` is the exception: it returns `FocusPosition`.

## ISO

```python
camera.set_iso(800)
camera.set_iso("800")
camera.set_iso("auto")

iso = camera.get_iso()
print(iso.iso, iso.automatic, iso.raw_value)
```

`set_iso()` accepts these sensitivities:

```text
200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500,
3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600
```

and `"auto"`.

Numeric strings are accepted and normalized before they are sent, so values
such as `"0800"` are written as `"800"`.

A few G7-specific cases are deliberately rejected:

- ISO 100, 125 and 160: the tested G7 applies ISO 200 instead;
- `"i_iso"`: the camera accepts it but remains in automatic ISO.

The library returns `ValueError` rather than silently accepting those
results.

`get_iso()` returns `IsoSetting`:

| Attribute | Meaning |
|---|---|
| `iso` | Integer sensitivity, or `None` in automatic mode. |
| `automatic` | `True` for automatic ISO. |
| `raw_value` | Panasonic value such as `"800"` or `"auto"`. |

## Shutter speed

`set_shutter_speed()` takes a string. You may use the value shown by the
camera or the Panasonic raw fraction:

```python
camera.set_shutter_speed("60")        # 1/60 s
camera.set_shutter_speed("2s")        # 2 s
camera.set_shutter_speed("2560/256")  # 1/1000 s
```

These are the 54 values accepted by the setter:

| Display | Meaning | Panasonic raw |
|---|---|---|
| `"4000"` | 1/4000 s | `3072/256` |
| `"3200"` | 1/3200 s | `2987/256` |
| `"2500"` | 1/2500 s | `2902/256` |
| `"2000"` | 1/2000 s | `2816/256` |
| `"1600"` | 1/1600 s | `2731/256` |
| `"1300"` | 1/1300 s | `2646/256` |
| `"1000"` | 1/1000 s | `2560/256` |
| `"800"` | 1/800 s | `2475/256` |
| `"640"` | 1/640 s | `2390/256` |
| `"500"` | 1/500 s | `2304/256` |
| `"400"` | 1/400 s | `2219/256` |
| `"320"` | 1/320 s | `2134/256` |
| `"250"` | 1/250 s | `2048/256` |
| `"200"` | 1/200 s | `1963/256` |
| `"160"` | 1/160 s | `1878/256` |
| `"125"` | 1/125 s | `1792/256` |
| `"100"` | 1/100 s | `1707/256` |
| `"80"` | 1/80 s | `1622/256` |
| `"60"` | 1/60 s | `1536/256` |
| `"50"` | 1/50 s | `1451/256` |
| `"40"` | 1/40 s | `1366/256` |
| `"30"` | 1/30 s | `1280/256` |
| `"25"` | 1/25 s | `1195/256` |
| `"20"` | 1/20 s | `1110/256` |
| `"15"` | 1/15 s | `1024/256` |
| `"13"` | 1/13 s | `939/256` |
| `"10"` | 1/10 s | `854/256` |
| `"8"` | 1/8 s | `768/256` |
| `"6"` | 1/6 s | `683/256` |
| `"5"` | 1/5 s | `598/256` |
| `"4"` | 1/4 s | `512/256` |
| `"3.2"` | 1/3.2 s | `427/256` |
| `"2.5"` | 1/2.5 s | `342/256` |
| `"2"` | 1/2 s | `256/256` |
| `"1.6"` | 1/1.6 s | `171/256` |
| `"1.3"` | 1/1.3 s | `86/256` |
| `"1"` | 1 s | `0/256` |
| `"1.3s"` | 1.3 s | `-85/256` |
| `"1.6s"` | 1.6 s | `-170/256` |
| `"2s"` | 2 s | `-256/256` |
| `"2.5s"` | 2.5 s | `-341/256` |
| `"3.2s"` | 3.2 s | `-426/256` |
| `"4s"` | 4 s | `-512/256` |
| `"5s"` | 5 s | `-682/256` |
| `"6s"` | 6 s | `-768/256` |
| `"8s"` | 8 s | `-853/256` |
| `"10s"` | 10 s | `-938/256` |
| `"13s"` | 13 s | `-1024/256` |
| `"15s"` | 15 s | `-1109/256` |
| `"20s"` | 20 s | `-1194/256` |
| `"25s"` | 25 s | `-1280/256` |
| `"30s"` | 30 s | `-1365/256` |
| `"40s"` | 40 s | `-1450/256` |
| `"50s"` | 50 s | `-1536/256` |

The tested G7 does not actually apply shutter speeds faster than 1/4000.
Requests for 1/5000 through 1/16000 can be echoed by the protocol while the
physical camera remains at 1/4000, so the library rejects them. Bulb is also
not exposed in 0.1.0.

Those raw values remain in `SHUTTER_DISPLAY_BY_RAW` because the mapping is
useful when reading and investigating camera responses; the values rejected
by the setter are collected in `SHUTTER_SPEED_UNSUPPORTED`.

Long exposures have another Panasonic quirk: the camera writes them back as
unsigned 16-bit values. For example, a 2 s write uses `-256/256`, while the
camera can report `65280/256`. `get_shutter_speed()` normalizes this
automatically.

`get_shutter_speed()` returns `ShutterSpeedSetting` with `raw_value`,
`display_value`, `seconds` and `bulb`.

## Aperture

`set_aperture()` accepts any of these forms:

| Form | Example |
|---|---|
| display string | `"5.6"` |
| raw integer key | `1280` |
| raw key string | `"1280"` |
| Panasonic fraction | `"1280/256"` |

The library knows these 24 aperture keys:

| f-number | Raw key | Panasonic value |
|---|---|---|
| f/1.7 | `392` | `392/256` |
| f/1.8 | `427` | `427/256` |
| f/2.0 | `512` | `512/256` |
| f/2.2 | `598` | `598/256` |
| f/2.5 | `683` | `683/256` |
| f/2.8 | `768` | `768/256` |
| f/3.2 | `854` | `854/256` |
| f/3.5 | `938` | `938/256` |
| f/4.0 | `1024` | `1024/256` |
| f/4.5 | `1110` | `1110/256` |
| f/5.0 | `1195` | `1195/256` |
| f/5.6 | `1280` | `1280/256` |
| f/6.3 | `1366` | `1366/256` |
| f/7.1 | `1451` | `1451/256` |
| f/8 | `1536` | `1536/256` |
| f/9 | `1622` | `1622/256` |
| f/10 | `1707` | `1707/256` |
| f/11 | `1792` | `1792/256` |
| f/13 | `1878` | `1878/256` |
| f/14 | `1963` | `1963/256` |
| f/16 | `2048` | `2048/256` |
| f/18 | `2134` | `2134/256` |
| f/20 | `2219` | `2219/256` |
| f/22 | `2304` | `2304/256` |

This table describes the values known to the protocol implementation, not
what every lens can physically use. The mounted lens and current focal
length determine the usable range. Check `get_lens_info()` and read back
with `get_aperture()` when the exact applied value matters.

The library sends aperture writes in Panasonic fraction form
`<key>/256`. On the tested G7, sending the bare key directly to `cam.cgi`
was rejected with `err_param`.

`get_aperture()` returns `ApertureSetting` with `raw_value` and `f_number`.

## Picture quality

Accepted values:

| Value | Output |
|---|---|
| `"fine"` | JPEG Fine |
| `"standard"` | JPEG Standard |
| `"raw_fine"` | RAW + JPEG Fine |
| `"raw_standard"` | RAW + JPEG Standard |
| `"raw"` | RAW only |

```python
camera.set_picture_quality("raw_fine")
quality = camera.get_picture_quality()

print(quality.includes_raw)
print(quality.includes_jpeg)
print(quality.jpeg_quality)
```

The G7 menu also advertises `mpo_fine` and `mpo_standard`, but marks them
disabled. They are therefore not accepted by the API.

A `raw_fine` capture on the test camera produced a JPG and RW2 with the same
file number.

## White balance

### Presets

```python
camera.set_white_balance("daylight")
```

Accepted presets:

| Value | Camera display |
|---|---|
| `"auto"` | AWB |
| `"daylight"` | Sun |
| `"cloudy"` | Cloud |
| `"shade"` | Shade |
| `"halogen"` | Light bulb |
| `"flash"` | Flash |

Read the active mode with:

```python
camera.get_setting("whitebalance")
```

`white_set1` through `white_set4` and WB fine adjustment are not exposed in
0.1.0.

`"color_temp"` is not accepted as a preset for `set_white_balance()`.
Use the Kelvin setter instead.

### Kelvin

```python
camera.set_white_balance_temperature(5000)
```

Valid range: **2500 K to 10000 K, in steps of 100 K**.

The G7 requires two separate writes: first it enters `color_temp` mode, then
the temperature is written. The method handles both requests.

To read the numeric Kelvin value back:

```python
camera.get_setting("whitebalance")  # raw_value == "color_temp"

item = camera.get_current_menu().find(
    "menu_item_id_whitebalance_color_temp"
)
if item is not None:
    print(item.attributes.get("option2"))
```

## Focus

### Focus-area position

```python
position = camera.set_focus_position(500, 500)
print(position.confirmed_x, position.confirmed_y)
```

`x` and `y` are integer Panasonic protocol coordinates in the range
0..1000. They are not a normalized full-frame coordinate system.

On the tested G7, the center is `500,500`. A grid sweep found an actually
reachable AF-area center of roughly:

- X: 296..703
- Y: 278..721

Requests outside that area are clamped by the camera. Inside the area, the
returned position is approximately 1:1, with occasional one-unit rounding.

These focus tests were performed with the physical focus selector on **MF**.

`FocusPosition` contains the requested `x`/`y`, the camera-confirmed
`confirmed_x`/`confirmed_y`, `raw_response` and `received_at`.

### One-shot autofocus

```python
camera.trigger_one_shot_autofocus()
```

This sends Panasonic `oneshot_af`. On the tested G7 it performs a momentary
autofocus while the physical selector remains on MF. The command does not
change the camera's focus mode.

## Capture

```python
result = camera.capture()
print(result.result)
```

`capture()` sends one `camcmd&value=capture` request and never retries it.

A successful `result.result == "ok"` means the CGI command was accepted. It
does not mean that a photo file is already available through Wi-Fi.

Because capture is not idempotent, the library treats an unconfirmed
response as an uncertain outcome:

- timeout or connection failure → `LumixCaptureUncertainError`;
- malformed XML or a response without `<result>` →
  `LumixCaptureUncertainError`, with the underlying `LumixProtocolError` as
  `cause`;
- an explicit Panasonic `err_*` response → `LumixCameraError`.

If `LumixCaptureUncertainError` is raised, do not blindly call `capture()`
again. The camera may already have taken the photo.

On the test G7, Wi-Fi content discovery/listing could lag behind the
capture. File discovery and download are not part of the 0.1.0 API.

In `raw_fine` mode, one tested capture produced a JPG and RW2 sharing the
same file number.

## Read-only information

| Method | Returns | Purpose |
|---|---|---|
| `get_state()` | `CameraState` | Current `getstate` data. |
| `get_setting(name)` | `SettingValue` | One raw Panasonic setting. |
| `get_iso()` | `IsoSetting` | ISO value and automatic flag. |
| `get_shutter_speed()` | `ShutterSpeedSetting` | Shutter display value and seconds. |
| `get_aperture()` | `ApertureSetting` | Aperture raw value and f-number. |
| `get_picture_quality()` | `PictureQualitySetting` | JPEG/RAW interpretation. |
| `get_capabilities()` | `CapabilityInfo` | Model, protocol version, advertised commands and specs. |
| `get_all_menu()` | `MenuInfo` | Complete menu description. |
| `get_current_menu()` | `MenuInfo` | Current menu values and enablement. |
| `get_lens_info()` | `LensInfo` | Lens aperture limits and power-zoom information. |

### CameraState

Useful properties include:

- `camera_mode`
- `battery`
- `sd_card_status`
- `sd_memory`
- `remaining_pictures`
- `remaining_video`
- `recording`
- `sd_access`
- `firmware_version`
- `lens_status`

The raw state mapping is available as `values`. `get(name, default)` and
`state[name]` are also supported.

### Other result types

`CapabilityInfo` provides `protocol_version`, `model_name`,
`camera_commands`, `camera_specs`, `supports_command()` and
`supports_spec()`.

`LensInfo` provides `open_aperture`, `closed_aperture`,
`maximum_shutter_raw`, `minimum_shutter_raw`, `has_power_zoom`,
`maximum_zoom` and `minimum_zoom`.

`MenuInfo` contains a tree of `MenuItem` objects. `find(item_id)` searches
that tree.

`AccessInfo` contains the parsed `req_acc` fields: `status`, `camera_name`,
`control_mode` and `security`.

## Errors and retry behavior

| Exception | Meaning |
|---|---|
| `LumixError` | Base library error. |
| `LumixConnectionError` | HTTP request could not be completed. |
| `LumixTimeoutError` | HTTP timeout. |
| `LumixCaptureUncertainError` | Capture was sent but its result could not be confirmed. Do not retry blindly. |
| `LumixProtocolError` | Camera response was invalid or did not match the expected protocol. |
| `LumixCameraError` | Panasonic returned an explicit error result such as `err_param` or `err_reject`. |
| `LumixNotConnectedError` | Operation requires an active session. |
| `LumixConnectionLostError` | Keepalive exhausted its retries and marked the session lost. |

Input validation uses `TypeError` for the wrong Python type and `ValueError`
for unsupported values.

Read retries apply only to connection-type failures. Camera-changing writes
are not automatically retried. Each individual request in a multi-step
operation is still sent only once.

## Keepalive

A connected camera runs a background `getstate` heartbeat every
`keepalive_interval` seconds, 10 s by default.

If a heartbeat fails, it is retried up to `keepalive_retries` times with
`keepalive_retry_delay` between attempts. When those attempts are exhausted,
the state becomes `CONNECTION_LOST`. The next camera operation raises
`LumixConnectionLostError`.

The G7 has also been observed to remain connected for some time without
traffic, so the minimum heartbeat actually required by the camera is still
uncertain. The 10 s interval is kept as the current conservative default.

## What was tested on the G7

The implementation was checked against a DMC-G7 with firmware D2.80. The
main hardware tests were:

| Area | Observation |
|---|---|
| Connection | `req_acc` → `recmode` → `getstate` works and `cammode=rec` confirms the remote mode. |
| ISO | Full 1/3-EV sweep of the supported values; 100/125/160 clamp to 200 and `i_iso` behaves as auto. |
| Shutter | 1/4000 is the fastest physically applied value; faster requests clamp. Long times are written signed and read back unsigned. |
| Aperture | Fraction write works; usable range follows the mounted lens and focal length. |
| Picture quality | Five exposed modes verified; `raw_fine` produced a JPG+RW2 pair. |
| White balance | Six presets checked on the camera display; Kelvin checked at 2500, 5000 and 10000 K. |
| Focus | `touch_trace` placement and the reachable AF-area range were measured; `oneshot_af` works in MF. |
| Capture | Single capture physically verified; Wi-Fi file availability was not immediate. |
| MF assist | Tested commands were rejected by this G7 and are not part of the public API. |

The full probe history and lower-level observations are kept in
`docs/USAGE.md` and `tools/probes/`.

## Protocol sources and reverse engineering

There is no public Panasonic DMC-G7 `cam.cgi` specification used by this
project. The implementation was built by comparing open-source
implementations, then testing the relevant behavior on the camera.

No third-party source code is copied into this project. The projects below
were used as protocol references at the listed revisions.

| Project | Studied file/function | Commit | Helped establish |
|---|---|---|---|
| [abichinger/pylumix](https://github.com/abichinger/pylumix) | [src/pylumix/core.py](https://github.com/abichinger/pylumix/blob/89a0da2e5f04c157f0ce9ffb77c63ad79bdb3356/src/pylumix/core.py) | [`89a0da2e`](https://github.com/abichinger/pylumix/commit/89a0da2e5f04c157f0ce9ffb77c63ad79bdb3356) | Access handshake (`req_acc`), generic get/set settings pattern. No focus/touch support. |
| [palmdalian/python_lumix_control](https://github.com/palmdalian/python_lumix_control) | [lumix_control.py](https://github.com/palmdalian/python_lumix_control/blob/dea94a4bcf37c95c67fdd29adc3b9d95a235ab3b/lumix_control.py) | [`dea94a4b`](https://github.com/palmdalian/python_lumix_control/commit/dea94a4bcf37c95c67fdd29adc3b9d95a235ab3b) | Manual-focus `camctrl&type=focus`, `mf_asst` queries, rack-focus (one-dimensional lens position, not image coordinates). |
| [peci1/lumix-link-desktop](https://github.com/peci1/lumix-link-desktop) | [Control.html](https://github.com/peci1/lumix-link-desktop/blob/59e98be8e87cd2da26a30de2e5fe5519165cd94d/Control.html) | [`59e98be8`](https://github.com/peci1/lumix-link-desktop/commit/59e98be8e87cd2da26a30de2e5fe5519165cd94d) | Setting names (`afmode`, `focusmode`, `mf_asst`, `mf_asst_mag`), AF-mode values, record-mode entry, UDP live view. |
| [davidkim9/LumixController](https://github.com/davidkim9/LumixController) | [app/js/Lumix.js](https://github.com/davidkim9/LumixController/blob/26764f1ef1579fdd650f5d84d20894184d2f7cf2/app/js/Lumix.js) | [`26764f1e`](https://github.com/davidkim9/LumixController/commit/26764f1ef1579fdd650f5d84d20894184d2f7cf2) | Live view and mode routing; capture methods; example AF-mode values. |
| [gphoto/libgphoto2](https://github.com/gphoto/libgphoto2) | [camlibs/lumix/lumix.c](https://github.com/gphoto/libgphoto2/blob/6361aa9cead68ebfb21cb65c445980ea21f6f2a8/camlibs/lumix/lumix.c) | [`6361aa9c`](https://github.com/gphoto/libgphoto2/commit/6361aa9cead68ebfb21cb65c445980ea21f6f2a8) | Shutter/aperture/ISO config writes, record-mode forcing, capability names (`oneshot_af_enable`, `touch_command_auto`, `af_size_change_pinch`). |
| [Rambalac/GMaster](https://github.com/Rambalac/GMaster) | [Core/Camera/Lumix.cs](https://github.com/Rambalac/GMaster/blob/e181ab1684c10d853989beb3bf9361fe6a760639/Core/Camera/Lumix.cs), [Core/Camera/CameraProfile.cs](https://github.com/Rambalac/GMaster/blob/e181ab1684c10d853989beb3bf9361fe6a760639/Core/Camera/CameraProfile.cs) | [`e181ab16`](https://github.com/Rambalac/GMaster/commit/e181ab1684c10d853989beb3bf9361fe6a760639) | Touch/AF-area protocol (`FocusPointMove` ×1000, `touch_trace` stages), `MfAssistAf()` = `oneshot_af`, DMC-G7 profile (`ManualFocusAF`), aperture keys (`ApertureBinary`), long-exposure signed form. |
| [Ultrawipf/qtpanaremote](https://github.com/Ultrawipf/qtpanaremote) | [mainwindow.cpp](https://github.com/Ultrawipf/qtpanaremote/blob/0a940180921aae45edcb4cca1511377a3abecc17/mainwindow.cpp) | [`0a940180`](https://github.com/Ultrawipf/qtpanaremote/commit/0a940180921aae45edcb4cca1511377a3abecc17) | Mode routing (video/picture/play). No AF implementation. |

The links point to the exact revisions that were inspected.

## Public constants

These names are exported by `lumix_g7`:

| Constant | Purpose |
|---|---|
| `ISO_SENSITIVITIES` | ISO sensitivities accepted by `set_iso()`. |
| `ISO_AUTO_VALUES` | Automatic ISO value (`{"auto"}`). |
| `SHUTTER_DISPLAY_BY_RAW` | Full Panasonic shutter raw/display mapping, including entries the setter rejects. |
| `SHUTTER_SPEED_UNSUPPORTED` | Raw shutter entries deliberately rejected by the setter. |
| `APERTURE_BY_KEY` | Known aperture raw-key/display mapping. |
| `PICTURE_QUALITY_VALUES` | Picture-quality values accepted by the setter. |
| `WHITE_BALANCE_PRESETS` | White-balance presets accepted by `set_white_balance()`. |
| `WHITE_BALANCE_TEMPERATURE_MIN` | 2500 K. |
| `WHITE_BALANCE_TEMPERATURE_MAX` | 10000 K. |
| `WHITE_BALANCE_TEMPERATURE_STEP` | 100 K. |

## Example

A complete single-shot example is in `examples/capture_photo.py`.

## Tests

```sh
uv run python -m unittest discover -s tests
```

The test suite is mocked and does not contact a camera.

## Project layout

```text
src/lumix_g7/       library
tests/              mocked unit tests
examples/           usage examples
tools/probes/       real-camera probe scripts
docs/USAGE.md       protocol notes and verified G7 behavior
```

## License

Apache License 2.0. See `LICENSE`.
