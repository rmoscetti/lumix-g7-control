# Usage guide

This guide covers practical use of `lumix-g7-control` with a Panasonic
DMC-G7. The behavior described here was tested on a DMC-G7 running firmware
D2.80.

The [README](../README.md) contains the full API reference and value tables.
This guide focuses on how to use the library safely and on camera behaviors
that are easy to misread from the CGI responses alone.

## Before you start

The camera must be reachable by IP. The default host used by the library is:

```text
192.168.54.1
```

The exposure tests for this project were performed with the physical mode
dial on **M**. Other modes may limit or change exposure settings.

Focus-area placement and one-shot autofocus were tested with the physical
focus selector on **MF**.

Use the context manager when possible:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode, state.battery)
```

The context manager calls `connect()` on entry and `close()` on exit.

## Connection

`connect()` performs the remote-control sequence:

```text
req_acc
recmode
getstate
```

The session is accepted only when `getstate` reports:

```text
cammode=rec
```

`recmode` is the Panasonic remote recording mode. It is not the same thing as
the physical M position on the exposure dial.

A basic connection without a context manager looks like this:

```python
from lumix_g7 import LumixCamera

camera = LumixCamera("192.168.54.1")

try:
    camera.connect()
    print(camera.connection_state)
finally:
    camera.close()
```

## Writing settings safely

Read operations may retry connection failures. Camera-changing writes do not.

For settings with matching getters, use a read-write-read pattern when the
exact applied value matters:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    initial = camera.get_iso()

    camera.set_iso(1600)
    applied = camera.get_iso()
    assert applied.raw_value == "1600"

    camera.set_iso(initial.raw_value)
    restored = camera.get_iso()
    assert restored.raw_value == initial.raw_value
```

This pattern does not apply literally to every operation:

- `set_white_balance_temperature()` uses two write requests;
- `set_focus_position()` returns the camera-confirmed coordinates directly;
- `capture()` must not be retried blindly when its outcome is uncertain.

## ISO

API:

```text
get_iso() -> IsoSetting
set_iso(value) -> CommandResult
```

Accepted values:

```text
200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500,
3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600
auto
```

Examples:

```python
camera.set_iso(800)
camera.set_iso("800")
camera.set_iso("auto")

iso = camera.get_iso()
print(iso.iso, iso.automatic, iso.raw_value)
```

Numeric strings are normalized before the request. For example, `"0800"` is
sent as `"800"`.

The following G7-specific cases are rejected by the library because the
camera does not apply them as requested:

- 100, 125 and 160 end up at ISO 200;
- `i_iso` is accepted by the camera but leaves ISO in automatic mode.

With the camera set to 1/3-EV ISO steps, the exposed values above were
applied exactly. If the camera is switched to 1-EV steps, third-stop values
may be rounded by the camera. Read back with `get_iso()` when that matters.

The CGI request is:

```text
cam.cgi?mode=setsetting&type=iso&value=<value>
```

## Shutter speed

API:

```text
get_shutter_speed() -> ShutterSpeedSetting
set_shutter_speed(value: str) -> CommandResult
```

The setter accepts either the display form or the Panasonic raw fraction:

```python
camera.set_shutter_speed("1000")       # 1/1000 s
camera.set_shutter_speed("2s")         # 2 s
camera.set_shutter_speed("2560/256")   # 1/1000 s
camera.set_shutter_speed("-256/256")   # 2 s
```

### Shutter speed reference table

These are the 54 values accepted by `set_shutter_speed()`:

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

The same mapping is exported as `SHUTTER_DISPLAY_BY_RAW`. Entries known to the protocol but deliberately rejected by the setter are collected in `SHUTTER_SPEED_UNSUPPORTED`.

### Fastest applied shutter speed

On the tested G7, 1/4000 s is the fastest value that is physically applied.

Requests for:

```text
1/5000
1/6400
1/8000
1/10000
1/13000
1/16000
```

can be accepted and echoed by the CGI while the camera display remains at
1/4000. The library rejects those values instead of reporting a misleading
success.

Bulb is present in the raw mapping but is not part of the 0.1.0 API.

### Long exposures

Long exposures are written in signed form. For example:

```text
2 s -> -256/256
```

The camera may return the same value as an unsigned 16-bit number:

```text
65280/256
```

`get_shutter_speed()` normalizes this automatically.

## Aperture

API:

```text
get_aperture() -> ApertureSetting
set_aperture(value) -> CommandResult
```

Accepted input forms include:

```text
"5.6"
1280
"1280"
"1280/256"
```

### Aperture reference table

`APERTURE_BY_KEY` contains these 24 known keys:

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

These are protocol keys, not a guarantee that every mounted lens can use every value. The current lens and focal length determine the physically available range.

A value known to the Panasonic table may still be outside the current lens range.

Check the lens limits when needed:

```python
lens = camera.get_lens_info()
print(lens.open_aperture, lens.closed_aperture)
```

Then read the result back:

```python
camera.set_aperture("5.6")
print(camera.get_aperture().f_number)
```

The library sends aperture writes in fraction form:

```text
mode=setsetting&type=focal&value=<key>/256
```

Sending the bare key directly to the tested G7 produced `err_param`.
`set_aperture()` accepts a bare integer as Python input but converts it to the
fraction form before sending it.

On one tested lens/focal-length combination, requests below the available
limit were clamped by the camera to about f/4.1.

For known raw keys, `get_aperture()` uses the nominal f-number table. Unknown
raw keys use the protocol formula as a fallback.

## Picture quality

API:

```text
get_picture_quality() -> PictureQualitySetting
set_picture_quality(value) -> CommandResult
```

Accepted values:

```text
fine
standard
raw_fine
raw_standard
raw
```

Example:

```python
camera.set_picture_quality("raw_fine")

quality = camera.get_picture_quality()
print(quality.raw_value)
print(quality.includes_raw)
print(quality.includes_jpeg)
print(quality.jpeg_quality)
```

The G7 menu also advertises `mpo_fine` and `mpo_standard`, but marks them
disabled. They are not exposed by the API.

A tested `raw_fine` capture produced a JPG and RW2 sharing the same file
number.

## White balance

### Presets

API:

```text
set_white_balance(value) -> CommandResult
get_setting("whitebalance") -> SettingValue
```

Accepted presets:

```text
auto
daylight
cloudy
shade
halogen
flash
```

Example:

```python
camera.set_white_balance("daylight")
current = camera.get_setting("whitebalance")
print(current.raw_value)
```

The six presets were checked on the camera display.

`white_set1` through `white_set4` and white-balance fine adjustment are not
part of the 0.1.0 API.

`color_temp` is not accepted as a direct preset by `set_white_balance()`.
Use `set_white_balance_temperature()` instead.

### Kelvin

API:

```text
set_white_balance_temperature(kelvin) -> CommandResult
```

Range:

```text
2500 K .. 10000 K
step: 100 K
```

The tested G7 requires two requests:

```text
mode=setsetting&type=whitebalance&value=color_temp
mode=setsetting&type=whitebalance&value=color_temp&value2=<kelvin>
```

The method sends both.

A single combined write from another preset may return `ok` without applying
the requested temperature. The two-step sequence avoids that behavior.

2500 K, 5000 K and 10000 K were checked on the camera display.

To read the numeric temperature back:

```python
mode = camera.get_setting("whitebalance")
print(mode.raw_value)  # color_temp

item = camera.get_current_menu().find(
    "menu_item_id_whitebalance_color_temp"
)
if item is not None:
    print(item.attributes.get("option2"))
```

The numeric Kelvin value is stored in the menu item's `option2` attribute.

## Focus

### Focus-area position

API:

```text
set_focus_position(x, y) -> FocusPosition
```

The method sends a Panasonic `touch_trace` gesture:

```text
camctrl&type=touch_trace&value=start&value2=X/Y
camctrl&type=touch_trace&value=continue&value2=X/Y
camctrl&type=touch_trace&value=stop&value2=X/Y
```

Coordinates are integer Panasonic protocol units in the range 0..1000. They
are not normalized full-frame coordinates.

Example:

```python
position = camera.set_focus_position(500, 500)
print(position.confirmed_x, position.confirmed_y)
```

On the tested G7:

```text
center: 500,500
reachable X: about 296..703
reachable Y: about 278..721
```

Requests outside the reachable area are clamped by the camera. Inside the
area, returned positions are close to 1:1 with occasional one-unit rounding.

These tests were performed with the physical focus selector on **MF**.

`FocusPosition` contains both the requested coordinates and the coordinates
confirmed by the camera.

Occasional `err_reject` responses were seen while the camera was busy. The
library does not retry those writes automatically.

### One-shot autofocus

API:

```text
trigger_one_shot_autofocus() -> CommandResult
```

The command is:

```text
camcmd&value=oneshot_af
```

On the tested G7 it performs a momentary autofocus with the physical selector
left on MF. It does not change the focus mode.

### MF assist

MF-assist display commands tested on this G7 returned `err_reject` or
`err_non_support`.

There is no public MF-assist display API in 0.1.0.

## Capture

API:

```text
capture() -> CommandResult
```

The method sends exactly one request:

```text
cam.cgi?mode=camcmd&value=capture
```

A successful result means the CGI accepted the command:

```python
result = camera.capture()
print(result.result)  # ok
```

It does not mean the file is already available through Wi-Fi.

`capture()` is not idempotent and is never retried automatically.

### Uncertain outcomes

`LumixCaptureUncertainError` is raised when the command may have reached the
camera but the result cannot be confirmed. This includes:

- timeout;
- connection failure;
- malformed XML;
- XML without a valid `<result>`.

For malformed protocol responses, the underlying `LumixProtocolError` is
available as `cause`.

An explicit Panasonic `err_*` response remains a `LumixCameraError` because
the camera returned a defined result.

Do not call `capture()` again blindly after `LumixCaptureUncertainError`.
The camera may already have taken the photo.

### File availability

`capture()` does not wait for a file and does not poll the camera's storage.

On the tested G7, Wi-Fi content discovery/listing showed noticeable delay and
caching after a capture. This does not establish how long the physical SD
write takes.

File discovery and download are outside the 0.1.0 API.

## Camera state and information

### State

```python
state = camera.get_state()

print(state.camera_mode)
print(state.battery)
print(state.sd_card_status)
print(state.remaining_pictures)
```

`CameraState` also exposes the original mapping through `values`,
`get(name, default)` and `state[name]`.

### Generic settings

Use `get_setting()` when you need the raw Panasonic value for a setting that
does not have a dedicated getter:

```python
focus_mode = camera.get_setting("focusmode")
print(focus_mode.raw_value)
```

### Capabilities

```python
capabilities = camera.get_capabilities()

print(capabilities.model_name)
print(capabilities.protocol_version)
print(capabilities.camera_commands)
print(capabilities.camera_specs)
```

`supports_command()` and `supports_spec()` provide simple membership checks.

### Menus

```python
all_menu = camera.get_all_menu()
current_menu = camera.get_current_menu()

item = current_menu.find("menu_item_id_quality")
if item is not None:
    print(item.attributes)
```

`MenuInfo.find()` walks the nested `MenuItem` tree.

### Lens information

```python
lens = camera.get_lens_info()

print(lens.open_aperture)
print(lens.closed_aperture)
print(lens.has_power_zoom)
print(lens.minimum_zoom, lens.maximum_zoom)
```

## Keepalive and connection loss

While connected, the library sends `getstate` in the background every
`keepalive_interval` seconds. The default is 300 seconds.

If a heartbeat fails, it is retried according to `keepalive_retries` and
`keepalive_retry_delay`.

When those attempts are exhausted, the connection state becomes:

```text
CONNECTION_LOST
```

The next camera operation raises `LumixConnectionLostError`.

On the tested DMC-G7 (firmware D2.80) the remote session remained usable
after about 18 minutes without traffic, so the minimum heartbeat actually
required by the camera is not known. The 300-second default is a
conservative value, not a measured camera timeout.

Useful properties:

```python
print(camera.connection_state)
print(camera.is_connected)
print(camera.keepalive_active)
print(camera.last_heartbeat_at)
print(camera.last_error)
```

## Error handling

The main public exceptions are:

| Exception | Meaning |
|---|---|
| `LumixError` | Base library error. |
| `LumixConnectionError` | HTTP request failed. |
| `LumixTimeoutError` | HTTP request timed out. |
| `LumixCaptureUncertainError` | Capture may have been executed, but the result could not be confirmed. |
| `LumixProtocolError` | The camera response did not match the expected protocol. |
| `LumixCameraError` | Panasonic returned an explicit error such as `err_param` or `err_reject`. |
| `LumixNotConnectedError` | The operation requires an active session. |
| `LumixConnectionLostError` | Keepalive exhausted its retry policy. |

The library uses `TypeError` for the wrong Python input type and `ValueError`
for unsupported values.

## Out of scope in 0.1.0

The public API does not include:

- video control;
- live view or streaming;
- file discovery or download;
- Bulb;
- `white_set1` through `white_set4`;
- white-balance fine adjustment;
- MF-assist display control.

These limits describe the current API, not every capability present in the
Panasonic protocol.
