# Usage guide

Practical use of `lumix-g7-control` on a Panasonic DMC-G7. All behavior here
was tested on firmware D2.80.

The [README](../README.md) is the API overview. This guide focuses on safe use
and G7 behavior that CGI responses alone can hide.

## Before you start

The camera must be reachable by IP. Default host:

```text
192.168.54.1
```

Exposure tests used the physical dial on **M**. Focus placement and one-shot
AF used the focus selector on **MF**.

Use the context manager when possible:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode, state.battery)
```

The context manager connects on entry and closes on exit.

## Connection

`connect()` performs the remote-control sequence:

```text
req_acc
recmode
getstate
```

Connection is accepted only when `getstate` reports:

```text
cammode=rec
```

`recmode` is Panasonic's remote recording mode, not the physical **M** dial
position. Without a context manager:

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

Reads may retry connection failures; camera-changing writes do not. When the
exact applied value matters, read it back:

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

Exceptions to the simple read-write-read pattern:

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

Numeric strings are normalized (`"0800"` → `"800"`). The library rejects
values the tested G7 does not apply as requested:

- 100, 125 and 160 end up at ISO 200;
- `i_iso` is accepted by the camera but leaves ISO in automatic mode.

With 1/3-EV ISO steps, the listed values applied exactly. At 1-EV steps the
camera may round third-stop values; use `get_iso()` to confirm.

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

Accepted forms: display value or Panasonic raw fraction.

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

The mapping is exported as `SHUTTER_DISPLAY_BY_RAW`; rejected protocol values
are listed in `SHUTTER_SPEED_UNSUPPORTED`.

### Fastest applied shutter speed

The tested G7 physically applies at most 1/4000 s.

Requests for:

```text
1/5000
1/6400
1/8000
1/10000
1/13000
1/16000
```

can be echoed by CGI while the camera stays at 1/4000. The library rejects
these values. Bulb is mapped but not exposed in 0.1.0.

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

These are protocol keys. The mounted lens and focal length determine the
actual range.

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
`set_aperture()` accepts a bare integer but sends the fraction form. On one
tested lens/focal-length combination, values below the available limit clamped
to about f/4.1. `get_aperture()` uses the table for known keys and a formula
fallback for unknown keys.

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

`mpo_fine` and `mpo_standard` are advertised but disabled. A tested
`raw_fine` capture produced a JPG and RW2 with the same number.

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

All six presets were checked on the camera display. Custom slots and WB fine
adjustment are not exposed. Use `set_white_balance_temperature()` for
`color_temp`.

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

The method sends both. A single combined write can return `ok` without
applying the temperature. 2500 K, 5000 K and 10000 K were verified on display.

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

Kelvin is in the menu item's `option2` attribute.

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

Coordinates are Panasonic raw integers from 0..1000, not normalized frame
coordinates.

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

Outside values are clamped; inside values are close to 1:1 with occasional
one-unit rounding. Tests used the selector on **MF**. `FocusPosition` contains
requested and confirmed coordinates. Busy-camera `err_reject` responses are
not retried automatically.

### One-shot autofocus

API:

```text
trigger_one_shot_autofocus() -> CommandResult
```

The command is:

```text
camcmd&value=oneshot_af
```

On the tested G7 it performs momentary autofocus while the selector stays on
MF. It does not change focus mode.

### MF assist

Tested MF-assist display commands returned `err_reject` or `err_non_support`,
so 0.1.0 has no public MF-assist API.

## Capture

API:

```text
capture() -> CommandResult
```

The method sends exactly one request:

```text
cam.cgi?mode=camcmd&value=capture
```

`ok` means CGI accepted the command:

```python
result = camera.capture()
print(result.result)  # ok
```

It does not mean the file is already visible. `capture()` is non-idempotent
and is never retried automatically.

### Uncertain outcomes

`LumixCaptureUncertainError` means the command may have reached the camera but
the result is unknown. Causes include:

- timeout;
- connection failure;
- malformed XML;
- XML without a valid `<result>`.

Malformed responses keep the underlying `LumixProtocolError` in `cause`.
Explicit Panasonic `err_*` replies remain `LumixCameraError`.

Do not retry blindly after `LumixCaptureUncertainError`; the photo may already
exist.

### File availability

`capture()` does not wait for storage. A new item may appear later;
`discover_new_media()` polls until it appears or `discovery_timeout` expires.

## Media discovery and download

Media listing uses UPnP ContentDirectory (SOAP Browse, port 60606); downloads
use HTTP resources on port 50001 on the tested G7.

### Playmode requirement

On the tested DMC-G7 (D2.80), Browse works in **playmode** and returns
UPnPError 701 in recmode. Capture stays in recmode, so the workflow is:

```python
with camera.media_mode():            # enter playmode
    baseline = camera.get_media_list()

camera.capture()                     # exactly one request, in recmode

with camera.media_mode():            # enter playmode again
    new_items = camera.discover_new_media(baseline)

    for item in new_items:           # can be more than one
        resource = item.select_original()
        if resource is None:
            continue
        camera.download_media(resource.uri, destination)
```

`media_mode()` enters playmode and always attempts to restore recmode. If
restore fails, the final camera mode is unknown.

Exit rules:

- body success + recmode restore success -> normal exit;
- body error + restore success -> the original body error propagates;
- body error + restore error -> the original body error still propagates
  and the restore error is logged, never masking the body error;
- body success + restore error -> the restore error propagates (the
  camera mode is not guaranteed if the restore fails, e.g. on connection
  loss).

### Listing

```python
with camera.media_mode():
    items = camera.get_media_list()

for item in items:
    print(item.item_id, item.title, item.kind, item.upnp_class)
    for resource in item.resources:
        print(resource.uri, resource.protocol_info, resource.size)
```

`get_media_list()` paginates in pages of 50. It assumes neither one page nor
an order. Identity is the camera's `item_id`, never filename or list position.
Containers are accepted if returned.

### Discovery

```python
new_items = camera.discover_new_media(baseline)
```

New items are the `item_id` set difference (`after_ids - before_ids`):

- the filename numbering is **not** used: on the tested G7 it has gaps
  (e.g. `1000184` is followed by `1000189`);
- the camera's `UpdateID` is **not** used as a change signal: it stayed
  unchanged after a new file appeared on the tested camera;
- no `N -> N+1` or last-item logic is applied.

`baseline` is required: a previous listing or item-id collection. It is never
created implicitly after capture, because the new file may already be present.
Each poll rebuilds the listing.

Polling uses `poll_interval` (1 s default) until a new item appears or
`discovery_timeout` (30 s default) expires. Protocol faults raise immediately;
only connection failures use the read-retry policy. Discovery never calls
`capture()`.

### Download

```python
for item in new_items:
    resource = item.select_original()  # CAM_ORG JPEG, CAM_RAW RAW, then video
    if resource is None:
        continue
    camera.download_media(resource.uri, destination)
```

- URI: exactly the `<res>` metadata value, never rebuilt from a filename;
- transfer: streamed; no Content-Length or Range requirement;
- file: temporary sibling, atomically renamed on success;
- content: transferred as-is, without photographic validation.

Discovery may return several unordered items, so iterate over all of them.
`select_original()` uses only listed resources, in this order: `CAM_ORG`,
`CAM_RAW`, video, then the first resource.

### Keepalive coordination

`media_mode()` pauses keepalive heartbeats while playmode is active. The
configured interval is unchanged.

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

Use `get_setting()` for a raw Panasonic value without a dedicated getter:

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

`supports_command()` and `supports_spec()` are membership checks.

### Menus

```python
all_menu = camera.get_all_menu()
current_menu = camera.get_current_menu()

item = current_menu.find("menu_item_id_quality")
if item is not None:
    print(item.attributes)
```

`MenuInfo.find()` searches the nested menu tree.

### Lens information

```python
lens = camera.get_lens_info()

print(lens.open_aperture)
print(lens.closed_aperture)
print(lens.has_power_zoom)
print(lens.minimum_zoom, lens.maximum_zoom)
```

## Keepalive and connection loss

While connected, background `getstate` runs every `keepalive_interval` seconds
(300 s default). `media_mode()` pauses heartbeats.

Failures use `keepalive_retries` and `keepalive_retry_delay`. After exhaustion:

```text
CONNECTION_LOST
```

The next operation raises `LumixConnectionLostError`. The tested G7 (D2.80)
stayed usable after five idle minutes; its actual idle timeout is unknown.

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
| `LumixDiscoveryTimeoutError` | `discover_new_media()` reached `discovery_timeout` without new items. |

Input errors use `TypeError` for wrong Python types and `ValueError` for
unsupported values.

## Out of scope in 0.1.0

The public API does not include:

- video control;
- live view or streaming;
- Bulb;
- `white_set1` through `white_set4`;
- white-balance fine adjustment;
- MF-assist display control.

These are API limits, not a complete list of Panasonic protocol features.
