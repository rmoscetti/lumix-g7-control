# Lumix G7 Python control

Python library for experimental Wi-Fi control of the Panasonic Lumix DMC-G7.

**This is an unofficial, reverse-engineered project.** It was verified
mainly on a Panasonic Lumix DMC-G7 with firmware **D2.80**. It is not
affiliated with, endorsed by, or supported by Panasonic.

## Installation

The project uses [uv](https://docs.astral.sh/uv/). No global Python
install needed:

```sh
uv sync
```

## Quick start

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    print(camera.get_state())
```

The camera must be in **recording (M) mode** and connected to the
camera's own Wi-Fi access point.

## Examples

### Connect / context manager

```python
with LumixCamera("192.168.54.1") as camera:
    pass  # connected here, closed automatically on exit
```

### Read camera state

```python
state = camera.get_state()
print(state.camera_mode, state.battery, state.remaining_pictures)
```

### ISO

```python
camera.set_iso(800)          # or "800", or "auto"
iso = camera.get_iso()       # IsoSetting(iso=800, automatic=False)
```

Only the sensitivities the real G7 applies are accepted (see
`ISO_SENSITIVITIES`). Values below ISO 200 tested on the camera are
snapped to 200 and are rejected instead of being silently rounded.

### Shutter speed

```python
camera.set_shutter_speed("60")      # 1/60s, display form
camera.set_shutter_speed("2560/256")  # 1/1000s, raw Panasonic form
speed = camera.get_shutter_speed()  # ShutterSpeedSetting(display_value="60", seconds=1/60)
```

Verified on the physical display: values faster than 1/4000 are clamped
by the camera and are rejected by the setter. Long exposures (1.3s..50s)
are supported; the camera reports them back in unsigned 16-bit form,
which `get_shutter_speed()` normalizes to the signed keys.

### Aperture

```python
camera.set_aperture("5.6")   # display form, or raw key "1280", or "1280/256"
aperture = camera.get_aperture()  # ApertureSetting(f_number=5.6)
```

The range the lens really applies depends on the mounted lens and the
current focal length (see `get_lens_info()`); values outside it are
clamped by the camera, so always re-read the value actually applied.

### Picture quality

```python
camera.set_picture_quality("raw_fine")   # fine / standard / raw_fine / raw_standard / raw
quality = camera.get_picture_quality()
```

### White balance presets

```python
camera.set_white_balance("daylight")
# auto, daylight, cloudy, shade, halogen, flash
wb = camera.get_setting("whitebalance")
```

### White balance in Kelvin

```python
camera.set_white_balance_temperature(5000)  # 2500..10000, step 100
```

The G7 requires two separate writes (a combined single command is
silently ignored): the setter handles this internally.

### Focus position (MF required)

```python
position = camera.set_focus_position(500, 500)  # center
print(position.confirmed_x, position.confirmed_y)
```

Coordinates are Panasonic raw thousandths of frame width/height
(0..1000, top-left origin). Measured reachable area on our G7:
**X about 296..703, Y about 278..721**, `500,500` = center. The protocol
is `touch_trace` start → continue → stop; the camera echoes the nearest
grid-aligned position.

### One-shot autofocus

```python
camera.trigger_one_shot_autofocus()
```

Runs a momentary AF without changing focus or AF mode. Sent once, no
automatic retries.

> `close_focus_assist()` exists in the API but is **experimental and
> unverified**: on our G7 the underlying `asst_disp off` command was
> rejected by the camera (`err_reject`). It is a candidate for removal.

### Capture

```python
result = camera.capture()   # CommandResult(result="ok")
```

**`capture()` is not idempotent** — every accepted command is one
physical shot. A timeout or lost response means the **physical outcome
is uncertain**: the camera may have taken the photo anyway. **Never
retry `capture()` automatically.**

The photo file is written asynchronously and may not appear immediately
in the Wi-Fi file listing (which can be cached and lag by minutes). A
download timeout **does not mean the shot failed**: the camera may have
taken the photo even if the file is not yet visible. With
`raw_fine` the G7 produces a **JPEG + RW2 pair sharing the same file
number**. See `examples/capture_photo.py` for a complete shot + download
workflow.

### Capabilities, menus and lens info

```python
caps = camera.get_capabilities()   # model, supported camcmd/spec list
menu = camera.get_all_menu()       # complete menu description (allmenu)
menu = camera.get_current_menu()   # current values/enablement (curmenu)
lens = camera.get_lens_info()      # open/closed aperture, zoom limits
```

## Real-camera behavior notes

The full protocol details (quirks, verified sweeps, exact CGI) live in
`docs/USAGE.md`. Summary of what is verified on the real G7 (D2.80):

- connect sequence: `req_acc` → `recmode` → `getstate`;
- a background `getstate` keepalive runs every 10 seconds by default
  (its necessity is still under investigation);
- shutter faster than 1/4000 is physically clamped by the camera;
- ISO below 200 is physically snapped to 200;
- Kelvin WB needs two writes;
- `capture()` is non-idempotent and never retried.

## Tests

```sh
uv run python -m unittest discover -s tests
```

The suite is fully mocked: no camera is needed and no network access
is performed.

## Project layout

```
src/lumix_g7/       library
tests/              unit tests (mocked)
examples/           ready-to-use scripts
tools/probes/       real-camera probe/verification scripts
docs/USAGE.md       detailed verified protocol behavior
```
