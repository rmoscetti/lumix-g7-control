# lumix-g7-control

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="images/logo-light.png">
    <img src="images/logo-light.png"
         alt="lumix-g7-control logo"
         width="620">
  </picture>
</p>

`lumix-g7-control` is an experimental Python library for a Panasonic Lumix
DMC-G7 over Wi-Fi. It controls the camera through `cam.cgi` and handles media
through UPnP ContentDirectory plus the camera's download endpoint.

The API covers connection, state, exposure settings, white balance, focus,
single-photo capture, media discovery and download. It was developed and
tested on a **DMC-G7 running firmware D2.80**. Other bodies or firmware may
behave differently. The project is not affiliated with Panasonic.

The distribution is `lumix-g7-control`; import it as `lumix_g7`.

## Scope of 0.1.0

Included:

- connect and close a remote-control session;
- background `getstate` keepalive;
- read camera state, capabilities, menus and lens information;
- set ISO, shutter speed, aperture, picture quality and white balance;
- set Kelvin white balance;
- place the AF area and run one-shot AF;
- trigger one photo;
- discover captured media files and download them over Wi-Fi.

Not included:

- video control;
- live-view streaming;
- Bulb;
- custom white-balance slots and WB fine adjustment;
- MF-assist display control.

Unsupported values are documented only where the camera's response can be
misleading, for example when it clamps or ignores a request.

## Installation

The project uses [uv](https://docs.astral.sh/uv/):

```sh
uv sync
```

Python 3.11 or newer is required. The only runtime dependency is
`requests>=2.32,<3`.

## Network

The camera only needs to be reachable by IP; a direct Wi-Fi connection is not
required. The default host is `192.168.54.1`:

```python
from lumix_g7 import LumixCamera

camera = LumixCamera("192.168.54.1")
```

The verified HTTP ports on the tested DMC-G7 (firmware D2.80) are:

| Port | Purpose |
|---|---|
| `80` | `cam.cgi` control (state, settings, commands, capture) |
| `60606` | ContentDirectory SOAP Browse (media listing / discovery) |
| `50001` | media resource download |

These ports were verified on the tested DMC-G7 and may differ elsewhere.
HTTP sessions use `trust_env=False`.

`connect()` runs `req_acc` → `recmode` → `getstate`. `recmode` is Panasonic's
remote recording mode, not the physical **M** dial position. Exposure tests
were run with the dial on **M**.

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

Prefer the context manager: it connects on entry and closes on exit.

## Connection and session state

```python
camera = LumixCamera(
    "192.168.54.1",
    timeout=5.0,
    keepalive_interval=300.0,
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
| `connect()` | Opens the HTTP sessions (CGI control and media client), runs `req_acc` → `recmode` → `getstate`, checks `cammode=rec`, starts keepalive, and returns `self`. On failure both sessions are closed. |
| `close()` | Stops keepalive and closes both HTTP sessions. |
| `connection_state` | `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `CONNECTION_LOST` or `CLOSING`. |
| `is_connected` | `True` while the session is in `CONNECTED`. |
| `keepalive_active` | Whether the keepalive thread is alive. |
| `last_heartbeat_at` | Time of the last successful keepalive `getstate`. |
| `access_info` | Parsed result of `req_acc`. |
| `cached_state` | Most recent `CameraState` seen by `get_state()` or keepalive. |
| `last_error` | Most recent recorded `FailureInfo`, or `None`. |

### Reads and writes

Reads may retry connection failures according to `read_retries`. Writes are
never retried automatically. Kelvin white balance still uses two writes, and
focus placement uses three `touch_trace` writes.

Read a setting back when the exact applied value matters. `set_focus_position()`
already returns the camera-confirmed coordinates.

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

Numeric strings are normalized (`"0800"` → `"800"`). The library rejects
values that the tested G7 does not apply as requested:

- 100, 125 and 160 → the camera applies ISO 200;
- `"i_iso"` → the camera stays in automatic ISO.

`get_iso()` returns `IsoSetting`:

| Attribute | Meaning |
|---|---|
| `iso` | Integer sensitivity, or `None` in automatic mode. |
| `automatic` | `True` for automatic ISO. |
| `raw_value` | Panasonic value such as `"800"` or `"auto"`. |

## Shutter speed

`set_shutter_speed()` accepts the display value or Panasonic raw fraction:

```python
camera.set_shutter_speed("60")        # 1/60 s
camera.set_shutter_speed("2s")        # 2 s
camera.set_shutter_speed("2560/256")  # 1/1000 s
```

The setter accepts 54 values from 1/4000 s through 50 s. The complete raw/display mapping is in the [shutter speed reference table](docs/GUIDE.md#shutter-speed-reference-table).

The tested G7 applies at most 1/4000 s. Faster requests can be echoed while
the camera remains at 1/4000, so the setter rejects them. Bulb is not exposed
in 0.1.0. Rejected raw values remain in `SHUTTER_DISPLAY_BY_RAW` and are listed
in `SHUTTER_SPEED_UNSUPPORTED`.

Long exposures are written as signed values and may be read back unsigned;
`get_shutter_speed()` normalizes them automatically. Example: 2 s is written
as `-256/256` and may return as `65280/256`.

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

The library knows 24 aperture keys from f/1.7 through f/22. The complete key mapping is in the [aperture reference table](docs/GUIDE.md#aperture-reference-table).

The table describes protocol keys, not every value a mounted lens can use.
Check `get_lens_info()` and read back with `get_aperture()` when needed.

Writes use `<key>/256`; the tested G7 rejected a bare key with `err_param`.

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

`mpo_fine` and `mpo_standard` are advertised but disabled, so the API rejects
them. On the tested G7, `raw_fine` produced a JPG and RW2 with the same number.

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

Custom slots (`white_set1`..`white_set4`) and WB fine adjustment are not
exposed. Use `set_white_balance_temperature()` for `color_temp`.

### Kelvin

```python
camera.set_white_balance_temperature(5000)
```

Valid range: **2500 K to 10000 K, in steps of 100 K**.

The tested G7 needs two writes: enter `color_temp`, then set the temperature.
The method handles both. To read Kelvin back:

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

`x` and `y` are Panasonic raw coordinates from 0..1000, not normalized frame
coordinates. On the tested G7, center is `500,500`; the reachable AF-area
center was roughly:

- X: 296..703
- Y: 278..721

Outside values are clamped. Inside the area, returned coordinates are close
to 1:1 with occasional one-unit rounding. Tests used the physical selector on
**MF**.

`FocusPosition` stores requested and confirmed coordinates plus response data.

### One-shot autofocus

```python
camera.trigger_one_shot_autofocus()
```

On the tested G7, `oneshot_af` performs momentary autofocus while the selector
stays on MF. It does not change focus mode.

## Capture

```python
result = camera.capture()
print(result.result)
```

`capture()` sends one `camcmd&value=capture` request and never retries it.
`"ok"` means the command was accepted, not that the file is already visible.

An unconfirmed response is treated as uncertain:

- timeout or connection failure → `LumixCaptureUncertainError`;
- malformed XML or a response without `<result>` →
  `LumixCaptureUncertainError`, with the underlying `LumixProtocolError` as
  `cause`;
- an explicit Panasonic `err_*` response → `LumixCameraError`.

After `LumixCaptureUncertainError`, do not retry blindly: the photo may already
exist. New files can appear in ContentDirectory later; `discover_new_media()`
polls until a new item appears or `discovery_timeout` expires.

In `raw_fine` mode, one tested capture produced a JPG and RW2 sharing the
same file number.

## Media discovery and download

Media listing uses UPnP ContentDirectory; downloads use the resource URI the
camera returns. On the tested G7, Browse works in playmode and returns UPnPError
701 in recmode.

`media_mode()` enters playmode and always attempts to restore recmode. If
restore fails, the final mode is unknown. Capture stays in recmode, so the
workflow is baseline → capture → discovery/download.

Typical workflow:

```python
with camera.media_mode():
    baseline = camera.get_media_list()

camera.capture()

with camera.media_mode():
    new_items = camera.discover_new_media(baseline)

    for item in new_items:                # can be more than one
        resource = item.select_original()  # the original JPEG/RAW/video
        if resource is None:
            continue
        camera.download_media(resource.uri, destination)
```

Methods:

| Method | Purpose |
|---|---|
| `media_mode()` | Context manager that enters playmode and restores recmode on exit. |
| `get_media_list()` | Enumerate all media items through ContentDirectory (paginated SOAP Browse on port 60606). |
| `discover_new_media(baseline)` | Poll until items not in `baseline` appear; `LumixDiscoveryTimeoutError` on timeout. |
| `download_media(uri, destination)` | Stream a resource URI to a caller-controlled file (port 50001). |

Discovery compares `item_id` sets (`after_ids - before_ids`). It does not use
filename order, N+1 logic, or `UpdateID`. The required baseline is the
pre-capture listing (or a collection of item ids). Polling stops on a new item
or `discovery_timeout`; protocol faults propagate immediately, while connection
failures follow the read-retry policy.

`download_media()` streams the exact metadata URI. It does not require
Content-Length or HTTP Range. A temporary sibling file is atomically renamed on
success, so a failed transfer does not leave a partial destination.

Media types:

| Type | Purpose |
|---|---|
| `CameraMediaItem` | One listing entry: `item_id`, `parent_id`, `title`, `kind`, `upnp_class`, `resources`. |
| `CameraResource` | One `<res>` of an item: `uri`, `protocol_info`, `size`, `attributes`. |
| `MediaDownloadResult` | Download outcome: bytes, HTTP status, content length, duration. |
| `select_original()` | Pick the original representation: `CAM_ORG` (JPEG), then `CAM_RAW` (RAW), then the video resource, using only resources the camera actually listed. |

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

`CapabilityInfo` exposes model/protocol data plus `supports_command()` and
`supports_spec()`. `LensInfo` exposes aperture, shutter and zoom limits.
`MenuInfo.find(item_id)` searches the menu tree. `AccessInfo` contains the
parsed `req_acc` fields.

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
| `LumixDiscoveryTimeoutError` | `discover_new_media()` polled until `discovery_timeout` without finding new items. |

Input validation uses `TypeError` for wrong Python types and `ValueError` for
unsupported values. Only connection-type read failures are retried; writes are
not.

## Keepalive

While connected, a background `getstate` runs every `keepalive_interval`
seconds (300 s by default). `media_mode()` pauses heartbeats while playmode is
active.

Failed heartbeats follow `keepalive_retries` and `keepalive_retry_delay`. After
exhaustion the state becomes `CONNECTION_LOST`; the next operation raises
`LumixConnectionLostError`.

The tested DMC-G7 (D2.80) remained usable after five idle minutes. Its actual
idle timeout is unknown.

## What was tested on the G7

Main hardware checks on the DMC-G7 (D2.80):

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
| Media discovery | ContentDirectory Browse (SOAP, port 60606) verified in playmode; recmode answers UPnPError 701. New file discovered by `item_id` diff; `UpdateID` stayed unchanged; filename numbering has gaps. |
| Media download | Resource URIs point at port 50001; body streamed without Content-Length; HTTP Range unreliable; the library transfers the binary content without validating the photographic structure. |
| MF assist | Tested commands were rejected by this G7 and are not part of the public API. |

Lower-level protocol observations are documented in `docs/GUIDE.md`.

## Protocol sources and reverse engineering

No public Panasonic DMC-G7 `cam.cgi` specification was used. The protocol was
reconstructed from the open-source references below and then checked on the
camera. No third-party source code is copied into this project.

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

`examples/capture_photo.py` shows the full single-shot workflow: connect,
read/set camera state, focus, baseline, one capture, discovery/download, restore
and close. It handles multiple new items and never retries an uncertain capture.

`examples/food_timeseries.py` is a fixed-settings RAW time series: one frame
every two minutes for two hours, as a simple controlled food/computer-vision
acquisition example. Settings are restored at the end; focus is set once
before the series.

## Tests

```sh
uv run python -m unittest discover -s tests
```

The tests are mocked and do not contact a camera. They are split because the
control and media paths use different protocols and lifecycle rules.

- `test_lumix_control.py`: `cam.cgi` connection, settings, focus, capture,
  keepalive, retries and errors.
- `test_lumix_media.py`: ContentDirectory, playmode, discovery, download,
  media-session lifecycle and example safety rules.

The split keeps camera-control tests separate from file-transfer tests.

## Project layout

```text
src/lumix_g7/       library
tests/              mocked unit tests
examples/           usage examples
docs/GUIDE.md       user guide and verified G7 behavior
```

## License

Apache License 2.0. See `LICENSE`.
