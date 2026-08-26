<p align="center">
  <img src="../images/expert_guide_logo.png"
       alt="Lumix G7 Vision Expert Guide"
       width="900"></p>

# Lumix G7 Vision - Expert Guide

This guide explains how Lumix G7 Vision works internally and how to extend it without breaking the assumptions that make the acquisition workflow reproducible.

It is intended for developers, advanced users, and researchers who need the Python primitives, internal data model, Panasonic protocol behavior, recovery logic, RAW-analysis pipeline, or extension architecture.

For project rationale and installation, see the [README](../README.md).

For normal operation of Setup, Optimize, Acquire, and Offline, see the [User Guide](USER_GUIDE.md).

The division is deliberate:

```text
User Guide   -> how to conduct an experiment
Expert Guide -> how Lumix G7 Vision conducts that experiment
```

This document therefore avoids repeating the complete operator workflow and the full Panasonic reference tables unless they are needed to explain an implementation detail.

## 1. Architecture at a glance

Lumix G7 Vision is divided into two layers:

```text
tools/
    operator-facing workflows

src/lumix_g7/
    reusable camera, acquisition, experiment, provenance, and analysis primitives
```

The four operational tools are:

```text
tools/lumix_setup.py
tools/lumix_optimize.py
tools/lumix_acquire.py
tools/lumix_offline.py
```

The package contains the reusable implementation:

```text
src/lumix_g7/
    __init__.py
    _control_client.py
    _media_client.py
    _setting_values.py
    acquisition.py
    camera.py
    errors.py
    experiment.py
    measurement.py
    models.py
    optimizer.py
    recovery.py
    roi.py
    sidecar.py

    analysis/
        __init__.py
        exif.py
        metrics.py
        raw.py
        sharpness.py
```

A useful conceptual view is:

```text
operator-facing tools
        |
        v
workflow orchestration
experiment.py  acquisition.py  recovery.py  measurement.py  optimizer.py
        |
        v
reusable domain primitives
sidecar.py  roi.py  analysis/*
        |
        v
camera facade
camera.py
        |
        v
private protocol clients and value conversion
_control_client.py  _media_client.py  _setting_values.py
        |
        v
Panasonic Lumix G7
```

This is a conceptual layering diagram, not a literal Python import graph. Some domain modules depend directly on other domain primitives. For example, `experiment.py` uses measurement, ROI, sidecar, and RAW-analysis functionality, while `recovery.py` uses acquisition, RAW decoding, ROI mapping, and sidecar provenance.

## 2. Architectural rules

Several design choices are more important than individual functions.

### 2.1 Tools are interfaces, not a second library

The final operational surface consists of exactly four tools.

Reusable logic belongs in `src/lumix_g7/`.

A tool may orchestrate operator interaction, but it should not become a hidden library that another tool must import simply because shared logic was left in the wrong place.

### 2.2 Camera protocol details stay behind `LumixCamera`

Higher-level code should normally work with:

```python
camera.get_iso()
camera.set_iso(800)
camera.capture()
camera.get_media_list()
```

rather than constructing Panasonic CGI requests directly.

The private control and media clients isolate protocol transport and parsing.

### 2.3 Pure numerical code stays independent of the camera

For example, `optimizer.py` operates on measured values supplied by callers.

It does not:

- open network connections
- capture photographs
- decode RAW files
- write manifests
- ask the operator questions

This makes the search logic deterministic and testable.

### 2.4 Provenance is written before convenience

When a physical operation can create an irreversible or ambiguous state, provenance is stored as soon as the necessary facts become known.

This is why capture journal, pending provenance, and final sidecars are separate artifacts.

### 2.5 Ambiguity stops the workflow

Lumix G7 Vision does not choose a capture by nearest timestamp, filename similarity, media numbering, or inventory order when identity is uncertain.

The rule is simple:

```text
one authoritative interpretation -> proceed
more than one plausible interpretation -> stop
```

## 3. Public package surface

The normal public entry point is:

```python
from lumix_g7 import LumixCamera
```

The package facade also exposes selected constants, models, and exceptions used by public client code.

Private implementation modules begin with an underscore:

```text
_control_client.py
_media_client.py
_setting_values.py
```

Application code should not depend on these private modules unless it is deliberately working on the package internals.

A minimal custom script is:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode, state.battery)
```

The context manager connects on entry and closes on exit.

## 4. `LumixCamera`

`LumixCamera` is the high-level camera facade.

It combines:

- connection lifecycle
- Panasonic CGI control
- setting reads and writes
- state parsing
- keepalive
- focus actions
- physical capture
- media-mode switching
- ContentDirectory browsing
- media discovery
- media download

The class hides most HTTP and XML details from callers.

## 5. Connection lifecycle

### 5.1 Connection states

`ConnectionState` defines:

```text
DISCONNECTED
CONNECTING
CONNECTED
CONNECTION_LOST
CLOSING
```

A camera that was never connected is different from a camera whose previously valid connection was later declared lost.

This distinction is reflected in the exception model.

### 5.2 `connect()`

`connect()` performs a fresh connection sequence.

Conceptually:

```text
close stale sessions
-> open control/media sessions
-> req_acc
-> recmode
-> getstate
-> verify camera is in recmode
-> mark CONNECTED
-> start keepalive
```

A failed connection does not leave the object marked as connected.

Calling `connect()` on an already connected object returns the same camera object.

### 5.3 Context-manager use

Preferred use is:

```python
with LumixCamera("192.168.54.1") as camera:
    ...
```

This gives lifecycle cleanup even when an exception escapes the block.

### 5.4 `close()`

Closing stops the keepalive worker and closes the underlying HTTP sessions.

Higher-level code should not rely on process termination as the normal cleanup mechanism.

## 6. Reads and writes have different retry semantics

This is one of the central safety decisions.

### 6.1 Reads

Idempotent reads may be retried after retryable connection failures.

Examples include:

```text
getstate
getsetting
menu information
media listing
```

The internal `_read()` helper applies the configured read retry policy.

A retry is acceptable because asking for the same state again does not create another photograph or alter the experiment.

### 6.2 Writes

State-changing camera commands are not automatically retried by the generic write path.

Examples include:

```text
set ISO
set aperture
set shutter
change camera mode
move focus area
capture
```

A network timeout after a write may mean:

```text
the command was never applied
```

or:

```text
the command was applied but the response was lost
```

Automatically sending the same write again can therefore change camera state twice.

### 6.3 Capture is stricter than ordinary writes

A repeated setting write may be undesirable.

A repeated shutter command can create a second physical image.

For this reason capture has its own uncertainty exception and must never be blindly retried.

## 7. Keepalive

A background worker periodically reads camera state while the session is connected.

The worker uses monotonic time for scheduling.

This matters because elapsed-time scheduling should not change if the system wall clock is adjusted.

Keepalive updates:

```text
cached_state
last_heartbeat_at
last_error
connection_state
```

If configured heartbeat retries are exhausted, the connection can transition to:

```text
CONNECTION_LOST
```

### 7.1 Keepalive and media mode

The tested G7 exposes media browsing reliably in playmode.

A simultaneous heartbeat that forces or assumes recording state could interfere with a media operation.

The camera therefore uses a shared playmode gate so that heartbeat and media-mode transitions do not race each other.

## 8. Camera state and information primitives

The high-level API returns typed objects rather than raw HTTP responses.

Important read operations include:

```python
camera.get_state()
camera.get_capabilities()
camera.get_all_menu()
camera.get_current_menu()
camera.get_lens_info()
camera.get_setting(name)
```

### 8.1 Camera state

`CameraState` preserves the complete Panasonic state mapping while exposing common properties such as:

```text
camera_mode
battery
sd_card_status
sd_memory
remaining_pictures
remaining_video
recording
sd_access
firmware_version
lens_status
```

The underlying mapping is immutable.

This preserves the observation received from the camera rather than allowing later code to mutate it accidentally.

### 8.2 Capabilities

`CapabilityInfo` stores:

```text
protocol_version
model_name
camera_commands
camera_specs
raw_response
received_at
```

It also provides:

```python
supports_command(...)
supports_spec(...)
```

Capability advertisements are useful protocol evidence, but they should not replace physical validation of camera behavior.

### 8.3 Menu information

Panasonic menu information is represented as a tree of `MenuItem` objects inside `MenuInfo`.

A menu item retains:

```text
item_id
attributes
children
```

`MenuInfo.find()` searches recursively by Panasonic item identifier.

This is used when a setting such as Kelvin white balance is exposed through menu metadata rather than a simpler scalar response.

### 8.4 Lens information

`LensInfo` can expose:

```text
open_aperture
closed_aperture
maximum_shutter_raw
minimum_shutter_raw
has_power_zoom
maximum_zoom
minimum_zoom
```

Do not confuse protocol-level possible values with what the currently mounted lens can physically apply.

## 9. Setting primitives

Dedicated getters return typed setting objects.

Common operations include:

```python
camera.get_iso()
camera.get_shutter_speed()
camera.get_aperture()
camera.get_picture_quality()
```

Corresponding setters include:

```python
camera.set_iso(...)
camera.set_shutter_speed(...)
camera.set_aperture(...)
camera.set_picture_quality(...)
```

White balance and focus have dedicated operations described below.

## 10. Typed setting models

`models.py` defines frozen data objects shared across the package.

### 10.1 `SettingValue`

Base representation:

```text
name
raw_value
received_at
```

### 10.2 `IsoSetting`

Adds:

```text
iso
automatic
```

The public camera layer can represent automatic ISO capability, even though the controlled Optimize workflow requires a deliberate numeric ISO.

### 10.3 `ShutterSpeedSetting`

Adds:

```text
display_value
seconds
bulb
```

This is important because Panasonic raw shutter values and human display notation are not interchangeable.

### 10.4 `ApertureSetting`

Adds:

```text
f_number
```

### 10.5 `PictureQualitySetting`

Adds:

```text
includes_raw
includes_jpeg
jpeg_quality
```

The operational scientific workflow requires RAW availability and also expects the configured RAW+JPEG behavior where the workflow depends on both forms.

## 11. Panasonic setting-value conversion

`_setting_values.py` contains the protocol conversion tables and conversion helpers.

Important concepts include:

```text
SHUTTER_DISPLAY_BY_RAW
SHUTTER_RAW_BY_DISPLAY
normalize_shutter_raw()
parse_fraction_256()
shutter_seconds()
```

The full operator shutter and aperture tables are kept in the User Guide.

The Expert Guide is concerned with why these conversions exist.

### 11.1 Shutter raw values

Panasonic commonly represents shutter using values relative to a denominator of 256.

Examples:

```text
1 s   -> 0/256
1/2 s -> 256/256
2 s   -> -256/256
```

Long exposures use signed values.

The camera can also expose the same signed 16-bit pattern through an unsigned representation. Normalization handles this before interpretation.

### 11.2 Unsupported values

Some shutter values are accepted or echoed by the protocol but are not physically applied by the tested G7.

In particular, values faster than 1/4000 s can be clamped by the camera.

The package therefore distinguishes:

```text
protocol accepts value
```

from:

```text
hardware applies value
```

This distinction is a recurring design principle throughout the project.

## 12. White balance primitives

White balance can be controlled through:

```python
camera.set_white_balance(...)
camera.set_white_balance_temperature(...)
```

Kelvin white balance is camera-specific and involves more than simply writing a numeric value.

The high-level API hides that protocol sequence.

The operational Setup workflow verifies the selected Kelvin value rather than assuming that a successful write response proves the final camera state.

## 13. Focus primitives

The camera API includes focus-area positioning and one-shot autofocus.

Typical operations are:

```python
camera.set_focus_position(x, y)
camera.trigger_one_shot_autofocus()
```

`FocusPosition` stores both requested and confirmed coordinates because the camera may align a requested point to its internal grid.

Coordinates use the Panasonic 0 to 1000 protocol space.

The User Guide contains the experimentally reachable region measured on the tested G7.

## 14. Physical capture

The public primitive is:

```python
camera.capture()
```

A successful call returns a `CommandResult`.

This method sends one physical capture command.

It intentionally does not:

- discover the new media item
- download the file
- write sidecar provenance
- automatically retry a failed response

Those responsibilities belong to higher acquisition primitives.

## 15. Capture uncertainty

`LumixCaptureUncertainError` exists because capture is non-idempotent.

If the response is lost or cannot be parsed, software cannot conclude that no image was created.

The state is:

```text
physical outcome unknown
```

not:

```text
capture failed
```

Higher-level code must preserve enough evidence for recovery and must not call `capture()` again merely because the original response was uncertain.

This rule is stronger than ordinary error handling.

It is part of the scientific integrity of the acquisition.

## 16. Media mode

The G7 media ContentDirectory is accessed while the camera is in playmode.

Use:

```python
with camera.media_mode():
    items = camera.get_media_list()
```

The context manager:

```text
enters playmode
-> yields control
-> attempts to restore recmode
```

If the body raises an exception and restoration also fails, the original body exception remains primary.

This avoids hiding the real failure behind a cleanup error.

## 17. Media objects

### 17.1 `CameraMediaItem`

A media item represents one ContentDirectory item.

Identity comes from its camera `item_id`.

### 17.2 `CameraResource`

One media item can expose multiple resources.

A resource stores:

```text
uri
protocol_info
size
attributes
```

The URI is preserved exactly as returned by the camera.

Code should not reconstruct a resource URL from an assumed filename.

### 17.3 CAM_RAW identity

Scientific RAW acquisition requires the exact Panasonic resource token:

```text
PANASONIC.COM_PN=CAM_RAW
```

Matching is token-exact within `protocol_info`.

Lookalikes such as:

```text
CAM_RAW_PREVIEW
XCAM_RAW
```

must not be accepted.

When a higher-level acquisition expects one RAW resource, zero or multiple exact `CAM_RAW` resources are treated as an error rather than selecting arbitrarily.

## 18. Media discovery

The usual physical acquisition sequence starts by recording the current media listing.

Conceptually:

```text
baseline item IDs
-> capture exactly once
-> discover items not present in baseline
```

Discovery identity is based on camera item IDs, not filename ordering.

`LumixDiscoveryTimeoutError` is different from an HTTP timeout.

It means:

```text
camera remained reachable
but no new media identity appeared before the discovery deadline
```

## 19. Download

`download_media()` downloads one explicit resource URI to a local destination.

A successful `MediaDownloadResult` records transfer information such as:

```text
uri
destination
bytes_transferred
http_status
content_length
duration_seconds
received_at
```

Download retry is fundamentally different from capture retry.

Once one exact camera media item and one exact RAW resource are known, repeating transfer of that same resource does not create another photograph.

## 20. Acquisition primitives

`acquisition.py` combines camera primitives into reusable acquisition operations.

Its responsibilities include:

- reading the current acquisition settings
- applying and verifying requested settings
- taking a media baseline
- writing pre-capture provenance
- sending one physical capture
- discovering the new camera item
- selecting the exact `CAM_RAW` resource
- writing pending provenance
- retrying download of the same known resource
- publishing the final sidecar from an already decoded `RawFrame` and an already determined analysis ROI
- removing transient provenance only after successful finalization
- providing the single-JPEG focal-length acquisition primitive used by Setup

RAW decoding and ROI mapping are deliberately supplied by the caller or by recovery before final sidecar publication. `capture_and_stage_download()` owns capture, discovery, pending provenance, and transfer; `finalize_download_with_sidecar()` receives the decoded RAW frame and final RAW-space ROI needed to publish durable provenance.

The operational tools use these primitives rather than reimplementing the physical acquisition sequence.

## 21. Settings verification

`apply_settings()` demonstrates the difference between sending a request and confirming a state.

Conceptually:

```text
set ISO
set aperture
set shutter
-> read current settings
-> verify exact requested state
-> verify RAW+JPEG requirement
```

If readback does not match, acquisition stops.

A camera `ok` response is not treated as sufficient proof.

Later RAW analysis can provide another independent verification against metadata recorded in the acquired file.

## 22. The capture and download state machine

A scientific capture moves through several knowledge states.

```text
before capture
    |
    v
capture journal
    |
    | media identity discovered
    v
pending provenance
    |
    | RAW downloaded and decoded
    v
final RAW + final sidecar
```

These stages are deliberately separate.

They represent different facts known at different times.

## 23. Capture journal

The fixed filename is:

```text
capture_journal.journal
```

A capture journal is written immediately before a physical capture.

At this point the new camera item does not yet exist as known provenance.

The journal can store:

```text
host timestamp
requested ISO
requested aperture
requested shutter
source ROI
baseline camera item IDs
measurement identity when applicable
series_index when applicable
```

An existing journal is never silently overwritten.

Its presence means that a previous physical capture attempt has not yet been fully resolved.

## 24. Pending provenance

After media discovery identifies the new camera item and RAW filename, the state can be promoted to:

```text
<raw_stem>.pending.json
```

Pending provenance adds authoritative media identity such as:

```text
item_id
raw_filename
```

It still does not contain final RAW-derived information such as focal length from the decoded file.

The RAW may not yet be local.

## 25. Final sidecar

A finalized RAW has:

```text
<raw_stem>.RW2
<raw_stem>.json
```

The final sidecar contains provenance rather than scientific analysis.

Typical fields include:

```text
schema_version
raw_filename
host_timestamp
host_unix_ms
focal_length_mm
roi
requested.iso
requested.aperture
requested.shutter_seconds
measurement_id and snr_esample when applicable
series_index when applicable
```

Optional identity fields are omitted when they do not apply.

Scientific measurements such as percentiles, RAW_EV, sharpness, and SNR are kept outside the sidecar.

## 26. Sidecar safety

`sidecar.py` validates filenames and paths before writing or deleting provenance.

Important protections include:

- RAW identity must be a plain `.RW2` filename
- path separators are rejected in `raw_filename`
- final sidecar name must match RAW stem
- pending sidecar name must match RAW stem
- timestamps must be timezone-aware
- ROI geometry must be valid
- requested settings must be positive finite values
- measurement identity is stored as a complete pair
- series identity must be valid when present
- writes are atomic

These checks protect both provenance correctness and filesystem containment.

## 27. Recovery model

`recovery.py` resolves persisted transient acquisition states.

Recovery is conservative.

It may:

- inspect a directory
- resolve a journal
- resume a pending download
- reconcile a matching journal and pending record
- finalize a local RAW
- write a final sidecar
- delete a transient record after successful promotion

Recovery never means:

```text
send another shutter command
```

## 28. Recovery directory classification

`inspect_recovery_directory()` classifies a directory as one of:

```text
no transient
journal only
one pending only
journal + one pending
ambiguous
```

More than one pending file is ambiguous and stops automatic recovery.

Transient symlinks are rejected.

A pending file must live directly inside the selected recovery directory.

These rules prevent recovery from following surprising filesystem paths or guessing among several captures.

## 29. Recovering a journal

A journal-only state means the physical capture may have occurred but media discovery was not completed.

Recovery compares:

```text
baseline camera item IDs stored before capture
```

with:

```text
current camera media item IDs
```

It proceeds only when one unambiguous new RAW resource can be identified.

The original capture is not repeated.

If multiple new plausible media items exist, recovery stops.

## 30. Recovering pending provenance

Pending recovery already knows:

```text
item_id
raw_filename
requested settings
capture timestamp
```

If the RAW is not local, recovery locates the exact item ID and exact `CAM_RAW` resource, verifies the filename, and retries only the download.

If the RAW is already local, recovery can continue from local data.

The RAW is decoded before final sidecar creation.

This supplies authoritative RAW geometry and focal-length metadata.

## 31. Journal and pending reconciliation

A crash can occur after pending provenance is written but before the earlier journal is deleted.

In that case both may exist.

The journal is not discarded merely because pending exists.

First, all overlapping provenance must agree.

Examples include:

```text
host timestamp
requested settings
source ROI
measurement identity
series_index
```

Only then can the older journal be considered redundant.

A mismatch stops recovery and preserves both records.

## 32. Experiment model

`experiment.py` owns the persistent experiment-level structure.

Its responsibilities include:

- experiment creation
- manifest reading and writing
- reference registration
- series-frame registration
- series planning
- slot-state derivation
- inventory rebuilding
- experiment validation

The manifest describes the experiment.

It does not replace the per-RAW sidecar.

## 33. Manifest authority

The project deliberately separates two forms of truth.

```text
RAW + final sidecar
    primary local per-capture provenance

manifest
    experiment definition + redundant index
```

The manifest contains experiment-level information that cannot be reconstructed safely from one RAW:

```text
experiment identity
setup
selected acquisition settings
series plan
```

Its inventory of completed files is redundant and can be rebuilt when local finalized artifacts are valid.

## 34. Series planning

The operator supplies:

```text
acquisition_minutes
step_minutes
start_delay_minutes
```

The tool derives:

```text
interval_seconds
requested_count
planned_start
```

For an exact divisible duration:

```text
requested_count = acquisition_minutes / step_minutes + 1
```

A 4-minute experiment with a 2-minute step therefore has:

```text
index 0 -> 0 min
index 1 -> 2 min
index 2 -> 4 min
```

Once `planned_start` is materialized, it is frozen.

## 35. Absolute timeline

Planned time for slot `i` is:

```text
planned_time(i) = planned_start + i * interval_seconds
```

The next deadline does not depend on when the previous capture finished.

This avoids accumulated drift.

If a program is stopped and resumed, the same formula is used against the original `planned_start`.

Resume never shifts the series to the restart time.

## 36. Explicit slot identity

Every planned time point is owned by one explicit:

```text
series_index
```

Series identity can be stored in:

- final sidecar
- pending provenance
- capture journal

It is never inferred from:

- RAW filename
- camera item number
- nearest timestamp
- manifest inventory order
- filesystem enumeration order

A series artifact without explicit slot identity is invalid for a materialized definitive series.

## 37. Derived slot states

`series_slot_status()` derives one state for each planned slot.

The possible states are:

```text
COMPLETE
UNRESOLVED
FUTURE
MISSED
```

### 37.1 COMPLETE

A validated final RAW and sidecar explicitly claim the slot.

### 37.2 UNRESOLVED

A journal or pending provenance record explicitly claims the slot.

### 37.3 FUTURE

The planned deadline has not arrived and no provenance claims the slot.

### 37.4 MISSED

The planned deadline has passed and no finalized or transient provenance claims the slot.

`MISSED` is derived.

It is not persisted as an independent database of missing time points.

## 38. Conflicting slot ownership

If two finalized RAWs claim the same `series_index`, the experiment is invalid.

If completed and transient provenance both claim the same slot, the experiment is invalid.

If multiple transients conflict, the workflow stops.

The software does not choose a winner.

## 39. Resume

The definitive resume sequence is conceptually:

```text
recover persisted series provenance
-> derive slot state again from local truth
-> stop if UNRESOLVED remains
-> rebuild redundant manifest inventory
-> continue FUTURE slots on original timeline
```

Resume must not:

- recapture COMPLETE slots
- replace MISSED slots with late photographs
- replan `planned_start`
- infer slot identity heuristically

## 40. ROI model

`roi.py` contains geometry only.

`AnalysisRoi` stores:

```text
left
top
right
bottom
image_width
image_height
```

Bounds follow Python half-open slicing:

```text
left <= x < right
top <= y < bottom
```

Normalized coordinates are derived properties.

## 41. ROI mapping

`map_roi()` transfers a ROI to a different image geometry using normalized coordinates.

The algorithm:

```text
left/top   -> floor
right/bottom -> ceil
-> clamp to target image bounds
-> reject empty result
```

Outward rounding prevents the mapped integer rectangle from accidentally shrinking the intended normalized region.

This is why a ROI selected on the setup JPEG can be mapped safely to the visible RAW mosaic even when image dimensions differ.

## 42. RAW decoding

`analysis/raw.py` isolates RAW decoding.

The analysis layer is intentionally separate from normal camera control.

A decoded RAW frame carries both:

```text
sensor mosaic
RAW metadata
```

Relevant metadata include:

```text
visible width
visible height
black levels
white level
CFA information
focal length
ISO
shutter
aperture
```

The RAW layer is the boundary where external RAW-decoding dependencies enter the analysis path.

## 43. CFA representation

The Bayer mosaic is treated as four physical sites:

```text
R
G1
G2
B
```

G1 and G2 are intentionally not merged at the primitive level.

They occupy different positions in the Bayer pattern and can be compared separately.

This supports both diagnostics and sharpness calculations.

## 44. RAW normalization

Scientific metrics are evaluated relative to RAW black and white levels.

The conceptual normalized signal is:

```text
(raw value - black level) / (white level - black level)
```

The implementation preserves diagnostically meaningful values outside an artificial 0 to 1 clamp when appropriate.

A normalized value is a sensor-level quantity.

It should not be interpreted as perceptual brightness.

## 45. Site metrics

`analysis/metrics.py` calculates per-site measurements.

`SiteMetrics` contains:

```text
label
mean_signal
p99_9
p99_99
clipped_fraction
```

These values can be calculated for:

```text
ROI
full visible frame
```

The separation allows the optimizer to focus on the scientific region while still retaining evidence about what happens elsewhere in the image.

## 46. Exposure classification

`optimizer.py` defines four exposure states:

```text
BLACK_LIMITED
SAFE
NEAR_WHITE
OVER
```

The current classification precedence is:

```text
BLACK_LIMITED
-> OVER
-> NEAR_WHITE
-> SAFE
```

Conceptually:

- non-positive mean or p99.9 values can indicate `BLACK_LIMITED`
- p99.9 at or above normalized white gives `OVER`
- p99.99 at or above normalized white gives `NEAR_WHITE`
- otherwise the measurement is `SAFE`

Clipped fraction is retained as a diagnostic but does not by itself determine the class.

## 47. RAW exposure target

The current target headroom is:

```text
RAW_EXPOSURE_TARGET_EV = 0.5
```

The target normalized green level is:

```text
2 ** (-0.5)
```

`RAW_EV` uses the larger p99.99 value of G1 and G2.

Conceptually:

```text
RAW_EV = log2(measured green level / target green level)
```

Therefore:

```text
RAW_EV = 0
```

means that the highest green p99.99 is half a stop below normalized white.

Negative values are below target.

Positive values are above target.

Exposure classification remains authoritative for unsafe states.

RAW_EV does not override `OVER`, `NEAR_WHITE`, or `BLACK_LIMITED`.

## 48. Shutter search

`find_target_shutter()` searches the discrete shutter table using real measured evaluations.

The evaluator supplied by the caller represents one actual measured shutter configuration.

The search never invents an unmeasured configuration.

Each shutter index is evaluated at most once during one search.

The search attempts to approach:

```text
RAW_EV == 0
```

while remaining within measured `SAFE` states.

If the target cannot be bracketed but SAFE values exist, the measured SAFE shutter with the smallest absolute RAW_EV is selected.

If no SAFE shutter exists, the result reports no safe solution.

## 49. Search limits

`max_shutter_seconds` is a search constraint.

It is not a redefinition of the global camera shutter table.

The current search treats the cap as an exclusive upper bound.

For example, a cap of:

```text
4.0
```

allows shutter durations below 4 seconds, not 4 seconds itself.

This distinction matters when interpreting operator parameters.

## 50. Search seeds after ISO or aperture changes

The optimizer can estimate a new starting shutter after an operator changes ISO or aperture.

For ISO:

```text
new_seconds = measured_seconds * old_iso / new_iso
```

For aperture:

```text
new_seconds = measured_seconds * (new_f / old_f) ** 2
```

The estimate is quantized to a supported shutter.

It is only a starting point for the next measured search.

It is never treated as a measured result.

## 51. Measurement records

`measurement.py` connects decoded RAW information with experiment and CSV records.

A `RawAnalysisRecord` represents one analyzed RAW together with:

- requested acquisition settings
- RAW metadata
- setting comparison results
- focal length
- timestamps
- ROI geometry
- ROI metrics
- full-frame metrics
- sharpness

The module provides conversion to stable CSV schemas.

## 52. Requested settings and RAW metadata

The analysis intentionally stores both:

```text
what software requested
```

and:

```text
what the RAW reports
```

These are different facts.

Example field groups include:

```text
requested_iso
raw_iso
iso_matches

requested_aperture
raw_aperture
aperture_matches

requested_shutter_seconds
raw_shutter_seconds
shutter_matches
```

`acquisition_settings_match` summarizes the relevant comparisons.

This design prevents the camera command from becoming its own evidence.

## 53. Sharpness

`analysis/sharpness.py` calculates comparative sharpness from green CFA sites.

The metric is intended for comparison under stable acquisition geometry.

It is not a universal image-quality score.

Keeping sharpness outside `optimizer.py` avoids mixing image-processing implementation with the pure shutter-search algorithm.

## 54. Temporal SNR

Temporal SNR is calculated only for deliberate same-setting replicas.

A measurement group is identified by:

```text
measurement_id
snr_esample
```

These fields form one provenance pair.

A selected SAFE RAW becomes the first frame in the SNR group.

For:

```text
snr_esample = 3
```

only two additional captures are needed.

Normal time-series frames must never be reused as SNR replicas because the sample may genuinely change over time.

## 55. Temporal SNR calculation

At matching sensor coordinates across deliberate replicas:

- coordinates clipped in any frame are excluded
- temporal mean contributes to signal
- frame-to-frame variation contributes to temporal noise
- SNR is signal divided by temporal noise
- SNR in dB uses `20 * log10(SNR)`

The output also records:

```text
valid_count
excluded_clipped_count
```

A measurement can retain the selected-frame diagnostics even when a complete valid four-site SNR result cannot be calculated.

## 56. The three CSV contracts

The User Guide explains how to use the three CSV files.

From the implementation perspective they have distinct schemas and regenerability properties.

### 56.1 `optimize/analysis.csv`

One row represents one selected measured optimization RAW.

It contains the detailed `RawAnalysisRecord` fields.

It does not create separate rows for SNR replicas.

### 56.2 `optimize/metrics.csv`

One row represents one selected optimization configuration plus its deliberate SNR group.

It contains the compact exposure summary and temporal-SNR fields.

This file depends on optimization RAWs and measurement-group provenance.

It cannot be reconstructed from `experiment/` alone.

### 56.3 `experiment/analysis.csv`

One row represents one planned slot classified `COMPLETE`.

The first fields are:

```text
series_index
planned_time
RAW_EV
```

followed by the detailed analysis record.

It excludes:

- reference RAW
- MISSED slots
- FUTURE slots
- unresolved slots
- optimization RAWs
- SNR replicas
- temporal-SNR columns

Rows are sorted by numerical `series_index`.

## 57. Atomic CSV analysis

Offline experiment analysis validates the experiment before generating the final CSV.

The output is written through a temporary file in the destination directory and then atomically replaces the target.

This protects an existing valid `analysis.csv` from being replaced by a partial file when analysis fails midway.

## 58. The four tools as orchestration layers

The tools combine package primitives with operator interaction.

### 58.1 `lumix_setup.py`

Responsibilities include:

- operator readiness confirmation
- setup camera preparation
- setup JPEG acquisition
- focal-length capture context
- ROI entry
- normalized ROI persistence
- `setup.json`

It should not become the owner of reusable camera protocol primitives.

### 58.2 `lumix_optimize.py`

Responsibilities include:

- reading completed setup
- operator-selected ISO and aperture
- real RAW exposure evaluation
- measured shutter search
- operator command menu
- deliberate temporal-SNR replicas
- optimization CSV output
- definitive experiment creation

The tool orchestrates camera-bound measurement while `optimizer.py` remains pure search logic.

### 58.3 `lumix_acquire.py`

Responsibilities include:

- reference capture
- operator sample boundary
- experiment-setting verification
- frozen timeline creation
- slot acquisition
- resume
- status
- series recovery orchestration

It must preserve explicit slot ownership and never replan an existing series.

### 58.4 `lumix_offline.py`

Responsibilities include:

- validation
- experiment analysis
- redundant manifest-index rebuild
- standalone or experiment recovery

Only recovery may require the camera.

The other offline operations are camera-free.

## 59. Error hierarchy

All package-specific errors derive from:

```python
LumixError
```

Important subclasses include:

```text
LumixConnectionError
LumixTimeoutError
LumixCaptureUncertainError
LumixProtocolError
LumixCameraError
LumixNotConnectedError
LumixConnectionLostError
LumixDiscoveryTimeoutError
```

### 59.1 `LumixConnectionError`

Represents HTTP communication failure.

It can retain:

```text
operation
url
duration_seconds
cause
http_status
raw_response
```

### 59.2 `LumixTimeoutError`

Represents a request timeout.

It is different from media discovery timeout.

### 59.3 `LumixCaptureUncertainError`

Represents a capture whose physical outcome is unknown.

This exception is a safety signal.

Do not catch it and immediately call `capture()` again.

### 59.4 `LumixProtocolError`

Represents a response that cannot be interpreted safely.

Examples include malformed XML or missing required protocol fields.

### 59.5 `LumixCameraError`

The HTTP exchange succeeded but the camera returned a Panasonic `err_*` result.

Transport success and camera acceptance are therefore separate concepts.

### 59.6 `LumixConnectionLostError`

A connection existed previously, but keepalive later declared it lost.

### 59.7 `LumixDiscoveryTimeoutError`

The camera remained reachable but no expected new media item appeared before the discovery deadline.

## 60. Why typed models are frozen

Most shared models are frozen dataclasses.

This is useful for observations and provenance.

A state object should represent:

```text
what was observed at one time
```

rather than:

```text
a mutable bag that later code can silently rewrite
```

Where raw mappings are retained, immutable wrappers are used when practical.

## 61. Filesystem safety

Several modules perform explicit path validation.

Important principles include:

- final provenance cannot point outside the selected acquisition directory
- pending provenance must be a real file, not a symlink
- journals use one fixed filename
- RAW identity is a filename, not an arbitrary path
- recovery does not follow external transient files
- analysis rejects unsafe output targets
- atomic writes are preferred for persistent metadata

These checks are part of the integrity model, not cosmetic defensive programming.

## 62. Testing strategy

The test suite is mostly offline.

It uses:

- deterministic camera stubs
- synthetic protocol responses
- synthetic RAW-like structures where appropriate
- real Panasonic G7 JPEG and RW2 fixtures
- integration-style workflow tests
- recovery crash-window tests
- timeline simulations
- clean-checkout GitHub Actions
- separate physical-camera validation

The package currently contains more than 1,100 automated tests.

The exact count can change as legacy tests are removed or invariants are consolidated.

The important acceptance condition is behavior, not preserving one historical count.

## 63. Real RAW fixtures

The repository contains deliberate Panasonic G7 fixtures under:

```text
tests/fixtures/
```

These are used to test behavior that synthetic arrays cannot fully represent, including real RAW decoding and metadata.

Fixtures are part of the source distribution but not the wheel.

## 64. What automated tests cannot prove

Offline tests can prove many software invariants.

They cannot prove that one physical camera applies every acknowledged setting exactly as requested.

The G7 has demonstrated cases where protocol acknowledgement and physical behavior differ.

Physical validation therefore remains necessary for hardware-specific claims.

The development loop is:

```text
implementation
-> automated tests
-> review
-> physical camera check
-> correction
```

## 65. Packaging boundary

The wheel is intentionally library-only.

Conceptually:

```text
wheel
    lumix_g7 package
```

The source distribution also contains project resources needed for development and reproducibility, including:

```text
README
docs
images
tools
tests
real fixtures
LICENSE
```

The four tools are not installed as entry points in the current 0.2.x series.

That decision is deliberate and should not be changed incidentally while working on unrelated features.

## 66. Scientific and safety invariants

These rules should be treated as architectural constraints.

### 66.1 Never retry an uncertain capture

A lost response is not proof that no image exists.

### 66.2 Retry transfer, not exposure

Once exact media identity is known, repeating download of that resource is safe.

### 66.3 Never infer series identity

Only explicit `series_index` owns a slot.

### 66.4 Never replan an existing timeline

`planned_start` is frozen once materialized.

### 66.5 Never replace MISSED with a late photograph

Missing data should remain missing.

### 66.6 Never use normal time points as temporal-SNR replicas

Experimental change and technical noise are different phenomena.

### 66.7 Preserve original RAW files

Future derived products such as calibrated or cropped images should not overwrite original RAW data.

### 66.8 Sidecar and manifest have different authority

Per-RAW provenance belongs to RAW plus final sidecar.

The manifest inventory is redundant.

### 66.9 Ambiguity must stop automatic recovery

No filename, timestamp, or numbering heuristic may silently decide capture ownership.

## 67. Extending camera control

When adding a new camera primitive:

1. determine whether it is a read or a write;
2. define whether retry is safe;
3. keep protocol mechanics behind `LumixCamera`;
4. return a typed model where the response has meaningful structure;
5. preserve raw response information when it is diagnostically useful;
6. test malformed and rejected responses;
7. validate behavior on the physical G7 before documenting it as supported.

Do not add a protocol value merely because the camera returns `ok`.

## 68. Extending acquisition

New acquisition behavior must preserve the physical-capture state machine.

Before changing the acquisition path, answer:

```text
Can this operation create a new physical image?
Can its response be lost after the image already exists?
What identity is known before capture?
What identity becomes known after discovery?
What state survives a crash at every boundary?
```

If the answer requires guessing after restart, the provenance design is incomplete.

## 69. Extending RAW analysis

A new RAW metric should ideally be:

- deterministic from RAW plus explicit analysis parameters
- independent of mutable camera state
- reproducible offline
- clear about ROI versus full-frame scope
- explicit about Bayer-site treatment
- explicit about clipping and invalid values
- testable on synthetic data
- validated on real RAW fixtures when format behavior matters

Scientific measurements should not be hidden inside acquisition sidecars.

## 70. Future ROI cropping

ROI cropping is a natural low-risk extension because normalized ROI geometry already exists.

The derived crop should:

- use the persisted ROI
- map through the same geometry rules as analysis
- be reproducible
- record enough provenance to identify its source RAW
- never replace the original RAW

Cropping should be treated as production of a derived image, not mutation of acquisition evidence.

## 71. Future color calibration

Experiment-wide color calibration should build on the existing reference acquisition.

A likely architecture is:

```text
reference RAW
-> identify reference patches
-> derive color transform/profile
-> validate transform
-> persist calibration provenance
-> apply to derived experiment images
```

The original RAW files should remain unchanged.

The calibration model should be associated explicitly with the experiment rather than inferred later from filenames or folder proximity.

Calibration should also define the color-processing path used before producing quantities such as CIELab.

## 72. Future object detection

Bounding-box identification for controlled food samples can be implemented as a derived-analysis layer.

It should consume stable acquired images rather than modify capture semantics.

A practical progression is:

```text
simple deterministic segmentation or contour methods
-> validated bounding boxes
-> trained detector only if needed
```

Controlled geometry and lighting should be used as an advantage rather than immediately assuming an unconstrained detection problem.

## 73. Future semantic segmentation

Semantic segmentation can use classical or learned methods.

If CNN-based models are introduced, the project will need new reproducibility contracts for:

- training data
- annotation version
- train/validation split
- model architecture
- model weights
- preprocessing
- inference version
- output provenance

A segmentation mask is a derived result and should remain traceable to the source image.

## 74. Future agentic control

An agentic layer must sit above deterministic safety primitives.

The agent should not be allowed to redefine low-level invariants such as:

```text
retry uncertain capture
guess series_index
shift frozen timeline
delete ambiguous provenance
```

A possible architecture is:

```text
agent
    |
    v
high-level allowed actions
    |
    v
deterministic Lumix G7 Vision API
    |
    v
camera / experiment
```

The deterministic layer remains the authority for whether an action is safe.

This is why an eventual agentic project may deserve a separate identity such as Lumix G7 Vision AI.

## 75. Development workflow

Use the existing environment and lockfile.

Common validation commands are:

```sh
uv run --no-sync python -m unittest discover -s tests
uv run --no-sync python -m compileall src tests tools
uv lock --check
uv build
```

Do not treat a passing local test run as proof of a clean repository checkout.

Local untracked files can accidentally satisfy dependencies that do not exist in CI.

GitHub Actions therefore remains an important independent environment.

## 76. Adding tests

Place a test at the lowest layer that owns the behavior.

Examples:

```text
Panasonic setting parsing
    -> camera/value tests

capture uncertainty
    -> camera/acquisition tests

pending recovery
    -> recovery tests

series_index ownership
    -> experiment/acquisition tests

RAW normalization
    -> analysis tests

shutter search
    -> optimizer tests
```

Do not keep a behavior test attached to a legacy example script merely to preserve historical test count.

## 77. Comments and documentation

Code comments should explain:

- why a behavior exists
- what invariant it protects
- what a non-obvious protocol representation means
- why a tempting alternative is unsafe

Comments should not narrate straightforward Python syntax line by line.

Public functions should explain their purpose and context before listing argument semantics.

The User Guide should remain operator-focused.

The Expert Guide should remain implementation-focused.

## 78. Public API reference

The main public primitive is `LumixCamera`.

The signatures below describe the current public camera surface. Private constructor hooks used by tests, such as `_session_factory`, are intentionally omitted from normal client documentation.

### 78.1 Construct a camera connection

```python
LumixCamera(
    host="192.168.54.1",
    *,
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

`host` is the camera address. A leading `http://` or `https://` is removed internally.

`timeout` is the per-request network timeout in seconds.

`keepalive_interval` is the normal delay between background `getstate` heartbeats.

`keepalive_retries` and `keepalive_retry_delay` control retries performed by the heartbeat worker before the connection is declared lost.

`read_retries` and `read_retry_delay` apply to retryable idempotent reads. They do not create automatic retries for writes or physical capture.

`access_delay` is the delay between the initial Panasonic access request and the command that enters recording mode.

`device_id` and `device_name` are sent during the Panasonic `req_acc` handshake.

All time and retry counts must satisfy the validation performed by the constructor. Negative retry counts or delays are rejected, and request/keepalive timeouts must be positive where required.

The usual pattern is:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
```

### 78.2 Lifecycle and connection properties

| Primitive | Return | Meaning |
| --- | --- | --- |
| `connect()` | `LumixCamera` | opens fresh control/media sessions, performs `req_acc -> recmode -> getstate`, then starts keepalive |
| `close()` | `None` | stops keepalive and closes the underlying sessions |
| `connection_state` | `ConnectionState` | current lifecycle state |
| `is_connected` | `bool` | true only when state is `CONNECTED` |
| `keepalive_active` | `bool` | whether the background keepalive thread is alive |
| `last_heartbeat_at` | `datetime | None` | timestamp of the last successful heartbeat |
| `last_error` | `FailureInfo | None` | most recently recorded package error |
| `access_info` | `AccessInfo | None` | parsed result of the access handshake |
| `cached_state` | `CameraState | None` | most recently cached camera state |

Calling `connect()` on an already connected instance is idempotent. Reconnecting after loss creates fresh control and media sessions rather than reusing stale ones.

### 78.3 Read camera state and capabilities

```python
camera.get_state() -> CameraState
camera.get_capabilities() -> CapabilityInfo
camera.get_all_menu() -> MenuInfo
camera.get_current_menu() -> MenuInfo
camera.get_lens_info() -> LensInfo
camera.get_setting(name: str) -> SettingValue
```

These operations are reads and use the configured read-retry policy for retryable connection failures.

`get_state()` requests the current camera state independently of the background heartbeat and refreshes `cached_state`.

`get_capabilities()` returns the camera-advertised command and feature sets.

`get_all_menu()` returns the complete Panasonic menu description.

`get_current_menu()` returns the current values and enablement information.

`get_lens_info()` returns the attached-lens aperture, shutter, and power-zoom information exposed by the camera.

`get_setting(name)` reads one Panasonic setting by CGI name. An empty setting name is rejected.

### 78.4 Exposure and quality settings

The typed getters are:

```python
camera.get_iso() -> IsoSetting
camera.get_shutter_speed() -> ShutterSpeedSetting
camera.get_aperture() -> ApertureSetting
camera.get_picture_quality() -> PictureQualitySetting
```

The corresponding setters are:

```python
camera.set_iso(value: int | str) -> CommandResult
camera.set_shutter_speed(value: str) -> CommandResult
camera.set_aperture(value: int | str) -> CommandResult
camera.set_picture_quality(value: str) -> CommandResult
```

`set_iso()` accepts one of the verified numeric ISO sensitivities or `"auto"`. Numeric strings such as `"800"` are accepted. Values known to be silently changed by the tested G7 are rejected rather than rounded.

`set_shutter_speed()` accepts either a supported display value such as `"1000"` or `"1.3s"`, or the corresponding Panasonic raw fraction. Known values faster than 1/4000 s and Bulb are rejected because they are not reliably applied by the tested G7.

`set_aperture()` accepts a supported display value such as `"8"`, a raw integer key such as `1536`, its string form, or a full fraction such as `"1536/256"`. The mounted lens may still clamp values outside its physical range, so callers should re-read the setting.

`set_picture_quality()` accepts:

```text
fine
standard
raw_fine
raw_standard
raw
```

These setters send state-changing commands without generic automatic retries. A successful `CommandResult` should not be treated as independent proof that the physical camera applied the requested state; readback remains important.

### 78.5 White balance

```python
camera.set_white_balance(value: str) -> CommandResult
camera.set_white_balance_temperature(kelvin: int) -> CommandResult
```

`set_white_balance()` accepts the confirmed presets:

```text
auto
daylight
cloudy
shade
halogen
flash
```

`set_white_balance_temperature()` accepts 2500 K to 10000 K in 100 K increments.

Kelvin white balance uses the G7-specific two-write sequence that first activates `color_temp` and then writes the Kelvin value. Both writes are non-retried state changes.

### 78.6 Focus

```python
camera.set_focus_position(x: int, y: int) -> FocusPosition
camera.trigger_one_shot_autofocus() -> CommandResult
```

`set_focus_position()` accepts Panasonic protocol coordinates from 0 to 1000 on each axis and performs the required touch-trace sequence.

The returned `FocusPosition` contains the camera-confirmed coordinates because the G7 can align a request to its internal focus grid.

The physical focus selector and camera mode still determine whether the requested focus operation is meaningful.

### 78.7 Physical capture

```python
camera.capture() -> CommandResult
```

`capture()` sends one shutter command exactly once.

A successful return means that Panasonic acknowledged the command. It does not mean that the resulting media item has already appeared in the ContentDirectory.

Connection loss or an unparseable response after the shutter command raises `LumixCaptureUncertainError` because the photograph may already exist.

Client code must not handle this exception by automatically calling `capture()` again.

### 78.8 Media mode and listing

```python
with camera.media_mode():
    items = camera.get_media_list()
```

`media_mode()` temporarily enters playmode and attempts to restore recmode on exit.

The keepalive worker is suspended while the shared media-mode gate is held so that a heartbeat does not interfere with ContentDirectory access.

```python
camera.get_media_list() -> tuple[CameraMediaItem, ...]
```

Media identity is the Panasonic `item_id`. The library does not derive identity from filenames or list position.

### 78.9 Discover new media

```python
camera.discover_new_media(
    baseline,
    *,
    poll_interval=1.0,
    discovery_timeout=30.0,
) -> tuple[CameraMediaItem, ...]
```

`baseline` is required and may contain `CameraMediaItem` objects or item-id strings.

Discovery repeatedly compares the current item-id set with the supplied baseline.

`poll_interval` must be non-negative.

`discovery_timeout` must be positive.

If no new item appears before the deadline, `LumixDiscoveryTimeoutError` is raised.

This method never captures a photograph. The caller must make the capture boundary explicit.

### 78.10 Download media

```python
camera.download_media(
    uri: str,
    destination: str | os.PathLike[str],
) -> MediaDownloadResult
```

`uri` must be the resource URI returned by the camera. It is not rebuilt from an assumed filename.

The transfer is streamed to a temporary sibling file and atomically renamed on success, so a failed transfer does not leave the destination as a valid-looking partial file.

This primitive performs one transfer attempt. Higher acquisition or recovery logic decides when retrying the same known resource is appropriate.

### 78.11 Typical public exceptions

Normal client code should be prepared for package exceptions including:

```text
LumixNotConnectedError
LumixConnectionError
LumixTimeoutError
LumixConnectionLostError
LumixProtocolError
LumixCameraError
LumixCaptureUncertainError
LumixDiscoveryTimeoutError
```

The most important distinction is between ordinary communication failure and `LumixCaptureUncertainError`.

The latter means that the physical outcome is unknown and must never be converted into an automatic shutter retry.

## 79. Internal module reference

| Module | Main responsibility |
| --- | --- |
| `__init__.py` | public facade and selected re-exports |
| `_control_client.py` | serialized Panasonic `cam.cgi` HTTP control |
| `_media_client.py` | UPnP ContentDirectory browsing and media transfer |
| `_setting_values.py` | setting tables and shutter conversion |
| `camera.py` | high-level camera lifecycle and public camera API |
| `models.py` | immutable shared response models |
| `errors.py` | package exception hierarchy |
| `acquisition.py` | generic capture, discovery, download, and finalization primitives |
| `sidecar.py` | journal, pending provenance, final sidecars |
| `recovery.py` | conservative transient-state recovery |
| `roi.py` | pure ROI geometry and remapping |
| `experiment.py` | manifest, series plan, registration, validation, slot state |
| `measurement.py` | RAW analysis records, setting verification, CSV serialization |
| `optimizer.py` | pure exposure classification and measured shutter search |
| `analysis/raw.py` | RAW decoding and metadata |
| `analysis/metrics.py` | CFA statistics and temporal SNR |
| `analysis/sharpness.py` | comparative green-site sharpness |
| `analysis/exif.py` | JPEG focal-length extraction |

## 80. Invariant checklist for code review

Before accepting a change, ask:

```text
Does this change add an automatic capture retry?
Does it infer identity from filenames or timestamps?
Can it shift an existing planned timeline?
Can it turn MISSED into a late COMPLETE observation?
Can it overwrite a RAW?
Can it delete unresolved provenance before finalization?
Can it select one of several plausible media items?
Can it make the manifest inventory more authoritative than final sidecars?
Can it mix experimental time points into temporal SNR?
Can it treat a successful Panasonic response as proof of physical application?
Can it make an offline operation depend unnecessarily on the camera?
Can it make a tool depend on another tool for reusable logic?
```

A "yes" does not automatically mean the change is impossible.

It does mean the design must be reviewed carefully before implementation.

## 81. Final perspective

Lumix G7 Vision is not only a collection of camera commands.

Its architecture is built around the idea that controlled image acquisition is part of the measurement.

The camera layer provides typed access to an imperfect physical protocol.

The acquisition layer separates physical capture from media discovery and download.

The provenance layer preserves what is known at each crash boundary.

The experiment layer gives each planned time point explicit identity on a frozen timeline.

The analysis layer turns RAW sensor data into reproducible measurements without rewriting the original evidence.

The optimizer selects only configurations that were actually measured.

These boundaries are what make the system extensible.

New functionality should build on them rather than bypass them.
