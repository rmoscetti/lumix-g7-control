# lumix-g7

Reusable Python library for the Panasonic Lumix DMC-G7 HTTP/CGI protocol.

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    print(camera.connection_state)
    state = camera.get_state()
    print(state.camera_mode, state.get("batt"))
    print(camera.get_iso().iso, camera.get_aperture().f_number)
    print(camera.get_capabilities().camera_commands)
```

`connect()` performs the G7 sequence verified on the project camera:

1. `req_acc` using the Lumix Link Desktop identity.
2. `recmode` after the access delay.
3. `getstate` validation with `cammode=rec`.
4. Automatic `getstate` keepalive every 10 seconds.

No live stream is started. All CGI requests share one internal lock, so user
operations and heartbeat requests cannot reach the camera concurrently.

Read-only APIs cover generic settings, typed ISO, shutter speed, aperture and
picture quality, plus capability, current/all menu and lens information.
Transient HTTP failures are retried only for these idempotent reads; protocol
errors and camera rejections are returned immediately.

`trigger_one_shot_autofocus()` runs the G7's momentary autofocus command. It
does not change `focusmode` or `afmode` and is never retried automatically.

`set_iso(value)` writes the ISO sensitivity using only values the G7
allmenu declares (see `docs/USAGE.md` for the full usage guide, including
the exact ISO value set exposed as `ISO_SENSITIVITIES`/`ISO_AUTO_VALUES`).

The default keepalive policy performs two retries after the initial failed
heartbeat, with two seconds between attempts. Exhausting the policy changes
the local state to `ConnectionState.CONNECTION_LOST`; reconnection is never
attempted automatically.

The library only emits records through Python's `logging` module. Applications
choose handlers, level and format.

## Protocol sources

- `abichinger/pylumix`, `src/pylumix/core.py`
- `palmdalian/python_lumix_control`, `lumix_control.py`
- `peci1/lumix-link-desktop`, `Control.html`
- `davidkim9/LumixController`, `app/js/Lumix.js` (DMC-G7K)
- `gphoto/libgphoto2`, `camlibs/lumix/lumix.c`
- `Rambalac/GMaster`, `Core/Camera/Lumix.cs` (DMC-G7 touch coordinates)

The CSV access responses `ok_under_research,...,open` and
`ok,...,encrypted`, recmode XML, getstate XML and 10-second keepalive were
also verified directly on the project DMC-G7.
