# Lumix G7 Vision - User Guide

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../images/logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../images/logo.png">
    <img src="../images/logo.png"
         alt="Lumix G7 Vision logo"
         width="620">
  </picture>
</p>

<p align="center"><strong>CONTROL - ACQUIRE - ANALYZE</strong></p>

This guide explains how to use Lumix G7 Vision as an experimental image-acquisition system with a Panasonic Lumix DMC-G7.

It is written for users who may be familiar with laboratory measurements but not with camera-control software, RAW image analysis, or Python packaging. The aim is not simply to provide commands to copy. Each stage explains what the software is doing, why that step matters, what the operator must decide, and what should be checked before moving on.

Lumix G7 Vision version 0.2.0 has been developed and hardware-tested with a Panasonic Lumix DMC-G7 running firmware D2.80. Other Panasonic models or firmware versions may behave differently.

This project is not affiliated with Panasonic.

## 1. How to use this guide

A complete Lumix G7 Vision experiment follows four stages:

```text
SETUP -> OPTIMIZE -> ACQUIRE -> OFFLINE ANALYSIS
```

The corresponding tools are:

| Stage | Tool | What you decide | What the software does |
| --- | --- | --- | --- |
| Setup | `tools/lumix_setup.py` | Illumination, framing, focus, white balance target, ROI | Captures the setup JPEG and saves the fixed geometry |
| Optimize | `tools/lumix_optimize.py` | ISO and aperture | Searches shutter speed using real RAW measurements |
| Acquire | `tools/lumix_acquire.py` | Reference placement, samples, duration, interval | Captures a reference and a time series on a fixed schedule |
| Offline work | `tools/lumix_offline.py` | Which experiment operation is needed | Validates, analyzes, rebuilds indexes, or recovers interrupted data |

The most important practical rule is that these stages are not interchangeable.

Do not optimize before setup is complete. Do not start a definitive time series before accepting an optimized exposure. Do not manually rename or rearrange RAW files after acquisition unless you fully understand the provenance model.

A photograph in this project is treated as measurement data. That means the image itself is important, but so are its settings, timing, ROI, series identity, and recovery history.

## 2. Before the first experiment

### 2.1 Camera preparation

The tested camera configuration is based on a Panasonic Lumix DMC-G7.

Before beginning, make sure that:

- the battery is sufficiently charged, or the camera has a suitable external power supply;
- an SD card is inserted and has enough free space;
- the camera is mounted in the final experimental position;
- the lens and focal length are appropriate for the scene;
- the illumination is stable;
- the computer can connect to the camera Wi-Fi network;
- the camera is placed in its Wi-Fi remote-control mode when the software is about to connect.

The default camera address used by the tools is:

```text
192.168.54.1
```

A different address can be supplied with `--host` if needed.

### 2.2 The first connection window is short

The G7 accepts the initial remote-control connection during a relatively short period after Wi-Fi remote mode is activated.

A reliable working sequence is therefore:

1. prepare the command in the terminal first;
2. activate Wi-Fi remote control on the camera;
3. connect the computer to the camera Wi-Fi network;
4. immediately run the prepared command.

Once the first connection has been established, the camera may remain in its Wi-Fi connection state for a long time. This does not by itself prove that the application keepalive is working, but it makes repeated physical Wi-Fi setup unnecessary during a normal connected session.

### 2.3 Focus, zoom, and camera position

The setup stage establishes the geometry that later analysis assumes is fixed.

Once setup has been accepted:

- do not move the camera;
- do not change zoom;
- do not refocus;
- do not alter framing.

The tools remind the operator to keep the physical focus selector on MF after the setup focus has been established.

This is not merely a photographic preference. If framing or focus changes, the same ROI may no longer describe the same physical part of the scene.

### 2.4 Python environment

Lumix G7 Vision requires Python 3.11 or newer.

The complete source-tree workflow uses the optional analysis and operator dependencies. From the project root, prepare the environment with:

```sh
uv sync --locked --all-extras
```

This installs the dependencies used for:

- camera communication;
- RAW decoding;
- numerical measurements;
- JPEG inspection and ROI annotation.

The distribution name is:

```text
lumix-g7-vision
```

while the Python import name is:

```python
import lumix_g7
```

In version 0.2.0 the four operational tools are source-tree scripts. They are not yet installed as terminal entry points by the wheel. This guide therefore assumes that commands are run from the project source tree.

## 3. Organizing an experiment

A simple working layout is:

```text
my_study/
    setup/
    optimize/
    experiment/
```

These directories have deliberately different purposes.

### `setup/`

This records the fixed photographic geometry:

- retained JPEG;
- ROI preview;
- focal length;
- white balance target;
- ROI coordinates.

### `optimize/`

This contains the temporary but valuable RAW files used to find a suitable exposure. These files document how the shutter decision was reached.

### `experiment/`

This is the definitive experiment. It contains:

- the experiment manifest;
- the reference RAW;
- the time-series RAW files;
- one final sidecar for each completed RAW;
- later offline analysis output.

Keeping these roles separate reduces the risk of confusing exploratory images with definitive experimental observations.

## 4. Stage 1 - Establish the setup

The setup stage answers three questions:

1. What physical field of view will be used?
2. What part of that field of view will be analyzed?
3. What white balance and focal length belong to this fixed geometry?

The tool is:

```text
tools/lumix_setup.py
```

### 4.1 Command

A typical command is:

```sh
uv run python tools/lumix_setup.py my_study/setup --host 192.168.54.1 --white-balance-kelvin 5000
```

The command-line arguments are:

```text
workspace                  setup directory
--host                     camera address, default 192.168.54.1
--white-balance-kelvin     requested Kelvin white balance, default 5000
```

The white balance value must be chosen for the illumination used in the experiment. The default of 5000 K is not a universal recommendation.

### 4.2 What the checklist means

The tool displays:

```text
Setup checklist:
- illumination ON
- X-Rite/target positioned
- physical focus selector on MF
- zoom/framing adjusted manually
- do not move zoom/focus after confirmation
Is the setup ready to start? [y/N]:
```

Answer `y` or `yes` only when the physical scene is actually ready. Answer `n` or `no`, or press Enter, to abort. The default is no.

The checklist is important because later stages assume that the setup geometry is stable. The software can read many camera settings, but it cannot know whether the tripod moved or whether the sample is physically in the wrong plane.

### 4.3 What happens after confirmation

The setup workflow performs the camera-side preparation required for the retained setup image. In particular it ensures RAW+JPEG capture, applies and verifies the requested Kelvin white balance, performs the setup focus action, captures the setup image, downloads the retained JPEG, and reads its focal length.

The terminal then reports something similar to:

```text
CAPTURE_ACCEPTED result='ok'
setup.jpg: .../setup.jpg
focal_length_mm: 18.0
item_id: 1000396
image width: 4592
image height: 3448
Inspect setup.jpg before entering ROI.
```

At this point, inspect `setup.jpg` before choosing the ROI.

### 4.4 Understanding the ROI

ROI means region of interest.

It is the rectangle inside the image that will later be used for RAW measurements. The ROI should therefore contain the part of the scene that is scientifically meaningful and should avoid irrelevant borders or objects that are not part of the measurement.

The tool asks:

```text
Enter ROI left top right bottom:
```

The four numbers are pixel coordinates in the setup JPEG:

```text
left top right bottom
```

For example, in a 4592 x 3448 image:

```text
1148 862 3444 2586
```

selects the central half of the image width and height.

The tool then shows the interpreted rectangle and asks:

```text
Use this ROI? [y/N]:
```

Confirm with `y` only after checking that the ROI is suitable.

### 4.5 Why normalized coordinates are also stored

The setup JPEG and the visible RAW sensor image are not exactly the same size.

For example, a setup JPEG may be:

```text
4592 x 3448
```

while the visible RAW data may be:

```text
4608 x 3464
```

Copying the same pixel coordinates directly would shift the region slightly.

Lumix G7 Vision therefore also stores normalized coordinates. A central ROI might be represented as:

```text
left_norm   = 0.25
top_norm    = 0.25
right_norm  = 0.75
bottom_norm = 0.75
```

When a RAW file is analyzed, those normalized coordinates are mapped to the RAW dimensions. In the example above, the corresponding RAW ROI becomes:

```text
1152 866 3456 2598
```

The idea is simple: preserve the same relative part of the image even when JPEG and RAW dimensions differ slightly.

### 4.6 Setup output

A successful setup contains exactly:

```text
setup/
    setup.jpg
    setup_roi.jpg
    setup.json
```

`setup.jpg` is the retained setup image.

`setup_roi.jpg` is an annotated copy showing the chosen ROI. The original `setup.jpg` is not overwritten.

`setup.json` contains three top-level elements:

```text
focal_length_mm
white_balance_kelvin
roi
```

It deliberately does not contain ISO, aperture, or shutter speed. Those are acquisition settings and are chosen during optimization.

### 4.7 When setup should be repeated

Repeat setup if any of the following changes:

- camera position;
- focal length or zoom;
- focus geometry;
- sample plane;
- illumination for which white balance was defined;
- ROI needed for the experiment.

Do not reuse an old setup simply because the camera is the same.

## 5. Stage 2 - Choose ISO and aperture, then optimize shutter

The second stage determines the exposure configuration used by the definitive experiment.

The tool is:

```text
tools/lumix_optimize.py
```

The central design principle is:

```text
ISO       -> operator choice
aperture  -> operator choice
shutter   -> software search
```

This separation matters because ISO and aperture affect more than brightness.

ISO influences amplification and noise. Aperture influences depth of field and optical behavior. Those choices belong to the experiment design.

For a chosen ISO and aperture, the software searches the available G7 shutter settings using measurements from real RAW files.

### 5.1 Command

A typical command is:

```sh
uv run python tools/lumix_optimize.py \
    my_study/setup \
    my_study/optimize \
    my_study/experiment \
    --iso 800 \
    --aperture 8 \
    --start-shutter 1 \
    --max-shutter-seconds 4.0 \
    --snr-esample 3
```

The arguments are:

```text
setup_workspace         completed setup directory
optimize_workspace      directory for optimization RAWs and CSV files
experiment_root         new definitive experiment directory
--host                  camera address
--iso                   operator-selected starting ISO, required
--aperture              operator-selected starting aperture, required
--start-shutter         first shutter used to seed the search, default "1"
--max-shutter-seconds   upper search limit in seconds, default 4.0
--snr-esample           number of same-setting frames used for temporal SNR, default 3
```

`--max-shutter-seconds none` removes the explicit search cap.

The experiment root must be fresh. The optimizer creates the definitive experiment only after you accept a configuration.

### 5.2 Understanding shutter notation

The G7 display notation and shutter time in seconds are not always written the same way.

For example:

```text
shutter display "2" -> 1/2 s -> 0.5 seconds
shutter display "1" -> 1 s
shutter display "2s" -> 2 seconds
```

This distinction is why the terminal may show both a display value and `shutter_s`.

### 5.3 What the optimizer actually measures

For each candidate shutter, the program captures a real RAW file and measures the selected ROI.

It does not assume that a requested setting produced the expected image. It decodes the RAW and checks the recorded camera metadata.

A measurement may look like:

```text
MEASURED iso=800 aperture=8.0 shutter=2 RAW_EV=-0.1518 sharpness_mean=0.0400 focal_length_mm=18.0 acquisition_settings_match=True raw_filename=DO1000401.RW2
```

This says:

- requested and recorded ISO are 800;
- aperture is f/8;
- the camera display value `2` represents 0.5 s;
- the measured RAW exposure is close to the target;
- a comparative sharpness value was calculated;
- focal length remains 18 mm;
- the RAW metadata agree with the requested acquisition settings.

### 5.4 RAW_EV in plain language

RAW_EV is a compact description of how the bright green sensor values compare with the exposure target used by the optimizer.

You do not need to treat RAW_EV as a conventional photographic light-meter reading. In this project it is an analysis quantity derived directly from the RAW sensor data.

A value close to zero means the measured exposure is close to the optimizer target.

The important idea is that the target is evaluated from actual RAW data, not from a brightness estimate made before capture.

### 5.5 Why green sensor sites are important

A Bayer sensor does not record red, green, and blue at every pixel. Individual sensor sites are assigned to different color filters.

There are two green site groups, commonly called G1 and G2. Lumix G7 Vision reports high percentiles and clipping for both groups because they provide a useful view of exposure behavior across the RAW mosaic.

For example:

```text
G1_p99.9
G2_p99.9
G1_p99.99
G2_p99.99
G1_clip
G2_clip
```

A percentile such as p99.9 asks: how bright is the value below which 99.9% of the measured sites fall?

This is more robust than looking only at the single brightest sensor site, which may be an isolated highlight or defect.

### 5.6 Clipping

Clipping occurs when sensor values reach the upper recording limit and can no longer represent additional light.

A small isolated count and widespread clipping are not the same thing. For this reason the optimizer reports clipping quantitatively instead of reducing the decision to a simple yes/no statement based on one pixel.

### 5.7 Sharpness

The optimizer also reports a sharpness metric.

Treat it as a comparative measurement, not an absolute score of image quality.

Meaningful comparisons require approximately the same:

- ROI;
- scene;
- geometry;
- focus;
- exposure conditions.

ISO noise can also influence a sharpness metric, so a larger number is not automatically a better experimental configuration.

### 5.8 Temporal SNR

Once a SAFE shutter has been selected for the current ISO and aperture, the tool can measure temporal signal-to-noise ratio, or SNR.

With:

```text
--snr-esample 3
```

three images at exactly the same settings form one SNR measurement group.

The first image is the already selected SAFE RAW. Only two additional captures are needed.

This distinction is important:

- these three images are deliberate technical replicas for SNR;
- ordinary time-series images acquired later are not SNR replicas.

The terminal reports values for R, G1, G2, and B, including signal, temporal noise, SNR, and SNR in decibels.

A higher SNR means that frame-to-frame variation is smaller relative to the measured signal. It should still be interpreted in the context of the experiment rather than as a universal pass/fail number.

### 5.9 The interactive decision prompt

After a measured configuration, the optimizer asks:

```text
next: iso N=manual ISO, f X=aperture, r=repeat, use=select, q=quit:
```

The choices are:

```text
use       accept the measured configuration
r         repeat optimization at the current operator choices
iso N     manually choose a new ISO, for example: iso 400
f X       manually choose a new aperture, for example: f 5.6
q         finish without selecting a configuration
```

The software never decides a new ISO or aperture on its own. If you enter a different ISO or aperture, that is a new operator decision. The software uses the previous real measurement only to choose a sensible starting shutter for the next search.

### 5.10 What is saved during optimization

A typical optimization workspace contains:

```text
optimize/
    raws/
        DO....RW2
        DO....json
        ...
    analysis.csv
    metrics.csv
```

The RAW files used during the search are kept. This makes the exposure decision inspectable rather than ephemeral.

`analysis.csv` stores detailed measurements for accepted SAFE measurements.

`metrics.csv` stores the compact optimizer-facing measurements, including RAW_EV and temporal SNR where available.

When you type `use`, the optimizer creates the definitive experiment root:

```text
experiment/
    manifest.json
    reference/
    series/
```

At this stage `reference/` and `series/` are still empty.

The selected acquisition settings are written to the experiment manifest.

### 5.11 Example from hardware validation

One real G7 validation run used:

```text
ISO       800
aperture  8.0
```

The optimizer searched real RAW captures and selected:

```text
shutter_seconds = 0.5
RAW_EV          = -0.1518
```

This example demonstrates the workflow. It is not a recommendation that every experiment should use ISO 800, f/8, or 0.5 s.

## 6. Stage 3 - Acquire the reference and time series

The third stage creates the definitive experimental data.

The tool is:

```text
tools/lumix_acquire.py
```

It has three subcommands:

```text
start
resume
status
```

### 6.1 What `start` does

`start` performs the complete fresh acquisition workflow:

1. reads the experiment created by the optimizer;
2. acquires or reuses the definitive reference;
3. asks the operator to place the samples;
4. verifies that the camera still matches the experiment settings;
5. creates the absolute time-series plan;
6. acquires slot 0;
7. continues the remaining planned slots.

The orchestration does not change exposure, zoom, focus, or white balance. It checks that the camera still matches the experiment.

### 6.2 Starting a series

A typical command is:

```sh
uv run python tools/lumix_acquire.py start \
    my_study/experiment \
    --host 192.168.54.1 \
    --acquisition-minutes 60 \
    --step-minutes 5
```

The optional argument:

```text
--start-delay-minutes
```

can delay the planned start of slot 0.

### 6.3 How the number of slots is calculated

You provide:

- total acquisition duration;
- interval between time points.

The duration must contain an integer number of intervals.

The number of requested frames is:

```text
number of intervals + 1
```

For example:

```text
acquisition duration = 4 min
step                 = 2 min
```

contains two intervals:

```text
0 -> 2 min
2 -> 4 min
```

so the series contains three slots:

```text
series_index 0   t = 0 min
series_index 1   t = 2 min
series_index 2   t = 4 min
```

A duration of 5 minutes with a 2-minute step is rejected because it would not define an integer number of equal intervals.

### 6.4 The reference image

If the experiment has no reference yet, `start` asks:

```text
place X-Rite/reference target in final sample plane, illumination ON, keep framing/zoom/focus unchanged
Is the reference target ready for capture? [y/N]:
```

Answer `y` or `yes` only after the reference is in the final sample plane. Answer `n` or `no`, or press Enter, to abort. The default is no.

The reference is acquired with the selected experimental exposure settings and stored separately under:

```text
experiment/reference/
```

The current workflow records a reference image, but the deferred X-Rite/Pantone color-calibration development phase is not part of version 0.2.0. The presence of a reference image should not be confused with a complete color-calibration pipeline.

### 6.5 Replacing the reference with samples

After the reference is complete, the program asks you to remove the target and position the real samples:

```text
reference complete: remove X-Rite, place experimental samples, do not move camera/zoom, keep MF, do not refocus, do not change exposure/WB
Are the experimental samples ready? [y/N]:
```

Answer `y` or `yes` only when the samples are correctly positioned. Answer `n` or `no`, or press Enter, to abort. The default is no.

Immediately after this confirmation, the program verifies the camera settings and materializes the definitive time-series plan.

### 6.6 The timeline is absolute

Suppose the series plan begins at time `T0` with a 120-second step.

The planned slots are:

```text
slot 0 -> T0
slot 1 -> T0 + 120 s
slot 2 -> T0 + 240 s
```

These times are fixed when the plan is created.

If acquisition and download of slot 0 take several seconds, slot 1 does not become:

```text
completion of slot 0 + 120 s
```

It remains:

```text
T0 + 120 s
```

This prevents delays from accumulating through a long experiment.

### 6.7 `series_index` is the identity of a time point

Every definitive series RAW carries an explicit integer `series_index` in its final sidecar.

For a three-frame series this is typically:

```text
0
1
2
```

This number is the authoritative identity of the time point.

Lumix G7 Vision does not guess slot identity from:

- filename;
- camera item number;
- file order;
- capture timestamp;
- nearest time.

This is important because all of those values can be misleading after interruption, recovery, copying, or missing frames.

### 6.8 The tool may appear quiet while it waits

During a time series, `lumix_acquire.py` does not necessarily print a message for every waiting period or every slot.

A quiet terminal can simply mean that the program is sleeping until the next absolute deadline.

Do not assume that the process has stopped only because no text is appearing.

If you need a read-only summary after the process has finished, use the `status` command.

### 6.9 Checking status

Run:

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

An example result is:

```text
total=3 complete=2 missed=1 unresolved=0 future=0
0  2026-08-25T16:01:17.515000+02:00  COMPLETE  series/DO1000409.RW2
1  2026-08-25T16:03:17.515000+02:00  MISSED  -
2  2026-08-25T16:05:17.515000+02:00  COMPLETE  series/DO1000410.RW2
```

The possible states are:

```text
COMPLETE     a final RAW and sidecar own the slot
FUTURE       the planned time has not arrived yet
MISSED       the planned time passed with no capture provenance
UNRESOLVED   capture-related provenance exists but the outcome still needs resolution
```

### 6.10 Why a missed slot stays missed

A time point that has passed without a definitive capture is reported as `MISSED`.

The program does not take a late photograph and pretend that it belongs to the earlier time.

This protects the time axis of the experiment.

For example, if slot 1 was planned for 16:03 but the program was stopped until 16:04, slot 1 remains missing. If slot 2 is still in the future, it can still be acquired at its original time.

### 6.11 Resuming an interrupted series

Use:

```sh
uv run python tools/lumix_acquire.py resume my_study/experiment --host 192.168.54.1
```

`resume` does not ask for a new duration or interval because the original series plan is already frozen.

Before continuing, it:

1. checks for recoverable capture provenance;
2. refuses ambiguous unresolved states;
3. rebuilds the redundant manifest index from validated local artifacts;
4. continues only with slots that are still `FUTURE`.

It does not recapture slots that are already `COMPLETE`.

It does not recapture slots that have become `MISSED`.

It does not create a new schedule.

### 6.12 A validated interruption example

In a real hardware validation, a three-slot plan had deadlines:

```text
slot 0 -> 16:01:17.515
slot 1 -> 16:03:17.515
slot 2 -> 16:05:17.515
```

The process was safely stopped after slot 0 had been fully finalized. Resume was started after slot 1 had expired but before slot 2.

The final status was:

```text
slot 0 -> COMPLETE
slot 1 -> MISSED
slot 2 -> COMPLETE
```

The original `planned_start` remained unchanged. This demonstrated that resume continues the original experiment rather than creating a new time axis.

## 7. What is stored in the definitive experiment

A typical completed experiment looks like:

```text
experiment/
    manifest.json
    reference/
        DO....RW2
        DO....json
    series/
        DO....RW2
        DO....json
        DO....RW2
        DO....json
    analysis.csv
```

`analysis.csv` appears after offline analysis has been run.

### 7.1 RAW files

The `.RW2` files are the original Panasonic RAW captures downloaded from the camera.

They are the primary image data. Lumix G7 Vision does not convert them into a new scientific image format before analysis.

### 7.2 Final sidecars

Each completed RAW has a JSON file with the same stem:

```text
DO1000405.RW2
DO1000405.json
```

The sidecar records the context needed to interpret that RAW, including:

- RAW filename;
- host capture timestamp;
- focal length read from the RAW;
- the concrete ROI mapped to that RAW geometry;
- requested ISO;
- requested aperture;
- requested shutter time;
- `series_index` when the RAW belongs to a time-series slot;
- `measurement_id` and `snr_esample` when the RAW belongs to a deliberate SNR measurement group.

Scientific measurements themselves are not stored in the sidecar. They can be recomputed from the RAW.

### 7.3 `manifest.json`

The manifest describes the experiment as a whole. It contains:

- experiment identity;
- creation time;
- setup context;
- selected acquisition settings;
- reference path;
- frozen series plan;
- inventory of completed series RAWs.

The manifest inventory is intentionally redundant.

The final per-RAW sidecars are the authoritative local source for individual RAW provenance. If the manifest index becomes stale, Lumix G7 Vision can rebuild it from the validated local artifacts.

### 7.4 Why there is both a sidecar and a manifest

Think of the difference this way:

```text
sidecar  -> tells the story of one RAW
manifest -> summarizes the experiment
```

If one RAW says it belongs to `series_index = 2`, that explicit local identity is more important than its position in a manifest list.

This design makes recovery safer after interruption or partial file operations.

## 8. Temporary provenance and safe recovery

A network-controlled camera creates a special problem: a timeout does not always tell us whether the physical shutter was activated.

Lumix G7 Vision therefore records temporary provenance around a capture.

### 8.1 Capture journal

Immediately before a physical capture, the software writes a capture journal.

At this moment the new camera media item does not exist yet, so the journal records what is already known:

- intended settings;
- capture timestamp;
- pre-capture media baseline;
- ROI context;
- optional series or measurement identity.

The journal means:

```text
a physical capture may have been attempted, but its new media identity has not yet been resolved
```

### 8.2 Pending provenance

After the camera media item and RAW filename have been identified, the software can write a `.pending.json` file.

Pending provenance adds information such as the camera item identity and the RAW filename, but the RAW may not yet have been completely downloaded and finalized.

### 8.3 Final sidecar

After the RAW exists locally, decodes correctly, and its final ROI and focal length are known, the definitive sidecar is written.

Only after successful finalization is the pending provenance removed.

### 8.4 Why the camera capture is not blindly retried

Suppose the software sends the shutter command and the network connection times out before the reply arrives.

Two possibilities exist:

```text
A. the camera did not take the photograph
B. the camera did take the photograph but the confirmation was lost
```

The computer cannot safely distinguish them merely from the timeout.

Repeating the shutter command could therefore create an unnoticed duplicate.

For this reason, Lumix G7 Vision does not blindly retry an uncertain physical capture.

Download retry is different. Once the camera item is known, retrying transfer of the same RAW does not create a new photograph.

## 9. Stage 4 - Work with an experiment after acquisition

The fourth tool is:

```text
tools/lumix_offline.py
```

It provides four subcommands:

```text
validate
analyze
rebuild-manifest
recover
```

The name `offline` describes its role outside the normal live acquisition workflow, but one important distinction must be understood:

```text
validate          fully offline
analyze           fully offline
rebuild-manifest  fully offline
recover           may connect to the camera
```

Recovery may need the camera if a RAW was identified but not yet downloaded, or if a capture journal must be reconciled with camera media.

## 10. Validate an experiment

Use:

```sh
uv run python tools/lumix_offline.py validate my_study/experiment
```

Validation does not modify the experiment.

It checks the consistency chain from the manifest to local RAW files, sidecars, and decoded RAW metadata.

A successful result looks similar to:

```text
VALID experiment_id=... reference=reference/DO....RW2 series_frames=12
```

Validation is useful before analysis, archiving, or sharing the experiment.

It can detect problems such as:

- unresolved capture provenance;
- missing RAW or sidecar;
- orphan sidecar;
- stale manifest index;
- contradictory requested and recorded metadata;
- invalid experiment structure.

The validator reports these problems rather than silently repairing them.

## 11. Analyze a completed series

Run:

```sh
uv run python tools/lumix_offline.py analyze my_study/experiment
```

The analyzer works only on slots currently classified `COMPLETE`.

It processes them in explicit `series_index` order and writes:

```text
experiment/analysis.csv
```

A successful terminal message looks like:

```text
ANALYZED experiment_id=... series_frames=... output=analysis.csv
```

The analysis is recomputed from local RAW data and final sidecars. This is an important reproducibility feature: the measurements do not have to be trusted simply because they were printed during live acquisition.

## 12. Rebuild a stale manifest index

Use:

```sh
uv run python tools/lumix_offline.py rebuild-manifest my_study/experiment
```

This command does not recreate a missing experiment definition from scratch.

It keeps the existing Manifest V1 experiment and rebuilds only the redundant reference and inventory indexes from validated local RAW and sidecar artifacts.

This distinction matters because the manifest contains experiment-level information that cannot be safely guessed from filenames alone.

A successful result looks similar to:

```text
REBUILT experiment_id=... reference=... series_frames=...
```

## 13. Recover an interrupted acquisition

Recovery is the operation to use when an acquisition left a capture journal or `.pending.json` file.

For an experiment root:

```sh
uv run python tools/lumix_offline.py recover my_study/experiment --host 192.168.54.1
```

For a standalone acquisition directory containing recoverable provenance:

```sh
uv run python tools/lumix_offline.py recover path/to/directory --host 192.168.54.1
```

Recovery is deliberately conservative.

If the local state is ambiguous, the program stops rather than choosing a file by timestamp, filename similarity, or another heuristic.

A useful rule is:

```text
uncertain identity -> preserve evidence and stop
unambiguous identity -> recover
```

### 13.1 Recovery when the RAW is already local

If the correct RAW already exists locally and the pending provenance is unambiguous, recovery can decode the RAW, create the final sidecar, and remove the pending file without needing to capture anything again.

### 13.2 Recovery when download is incomplete

If the camera media identity is already known but the RAW is not local, recovery can reconnect and retry download of that same media item.

This is safe because it does not create a second photograph.

### 13.3 Recovery never means "take the photo again"

Recovery is about resolving the result of a previous capture attempt.

It is not permission to send another shutter command for the same intended observation.

## 14. Understanding the measurements

This section explains the main quantities you will see in optimization and offline analysis.

### 14.1 RAW values

A RAW file contains values recorded close to the sensor level, before the full processing used to create a normal JPEG.

This makes RAW data useful for quantitative work, but the values still need interpretation. Sensor values have a black reference level, an upper usable range, and a Bayer color pattern.

### 14.2 Black level

A sensor does not necessarily encode complete darkness as numerical zero.

The black level describes the sensor baseline that should be considered when normalizing the recorded values.

Lumix G7 Vision reads the black-level information from the RAW metadata rather than assuming a universal constant.

### 14.3 White level

The white level describes the upper RAW code range used for normalization.

Values near the top of this range have little or no remaining headroom.

### 14.4 Normalized values

For exposure analysis, the RAW values are interpreted relative to black and white levels.

This makes a value near 0 correspond roughly to the dark end of the usable RAW range and a value near 1 correspond to the high end.

It does not mean that 0.5 is "half as bright" in every photographic or perceptual sense. It is a normalized sensor-level quantity.

### 14.5 Percentiles

The optimizer reports high percentiles such as p99.9 and p99.99.

A p99.9 value means that 99.9% of the relevant sensor sites are at or below that value.

Percentiles are useful because they describe the bright end of the image without allowing one extreme pixel to dominate the decision.

### 14.6 Clipping fraction

Clipping fraction reports how much of the measured region is at the upper limit.

A value such as:

```text
1.0e-06
```

means that clipping is extremely rare in that region.

The scientific meaning still depends on the scene. A tiny saturated reflection may be irrelevant, while saturation across the actual sample may be unacceptable.

### 14.7 RAW_EV

RAW_EV tells the optimizer whether the measured high-end green response is below or above its target.

The most useful interpretation for a user is:

```text
RAW_EV near 0 -> close to the optimizer exposure target
negative       -> below that target
positive       -> above that target
```

Do not confuse RAW_EV with the exposure compensation scale shown by a camera light meter. It is a project-specific quantity calculated from RAW measurements.

### 14.8 Temporal SNR

Temporal SNR measures repeatability across multiple captures made with the same settings.

The program compares the same sensor locations across deliberate technical replicas.

Conceptually:

```text
large signal + small frame-to-frame variation -> higher SNR
```

This tells you something about temporal measurement stability, not whether the photograph is aesthetically pleasing.

### 14.9 Sharpness

Sharpness is also a measurement, not a universal quality grade.

It is most useful when comparing images from the same scene, same ROI, same focus geometry, and reasonably comparable exposure conditions.

Use it as supporting evidence rather than as an automatic command to choose the largest value.

## 15. A complete worked example

This example shows the sequence of commands. The numerical exposure choices are illustrative and must be adapted to the real experiment.

Assume a project directory:

```text
study/
    setup/
    optimize/
    experiment/
```

### Step 1 - Setup

Prepare the camera and target, activate Wi-Fi remote mode, then run:

```sh
uv run python tools/lumix_setup.py study/setup --host 192.168.54.1 --white-balance-kelvin 5000
```

Respond to the operator prompts, inspect `setup.jpg`, enter the ROI, and confirm it.

Check that you have:

```text
study/setup/setup.jpg
study/setup/setup_roi.jpg
study/setup/setup.json
```

### Step 2 - Optimize

Choose ISO and aperture from your experimental requirements. For example:

```sh
uv run python tools/lumix_optimize.py \
    study/setup \
    study/optimize \
    study/experiment \
    --iso 800 \
    --aperture 8 \
    --start-shutter 1 \
    --max-shutter-seconds 4.0 \
    --snr-esample 3
```

Read the measured RAW values. If the resulting configuration is appropriate, type:

```text
use
```

Check that `study/experiment/manifest.json` exists and that the selected ISO, aperture, and shutter are the intended values.

### Step 3 - Acquire

For a one-hour experiment with one frame every 5 minutes:

```sh
uv run python tools/lumix_acquire.py start \
    study/experiment \
    --host 192.168.54.1 \
    --acquisition-minutes 60 \
    --step-minutes 5
```

Answer `y` to capture the reference when prompted, replace it with the samples, and answer `y` at the samples prompt only when the scene is final.

After acquisition, inspect status:

```sh
uv run python tools/lumix_acquire.py status study/experiment
```

### Step 4 - Validate

```sh
uv run python tools/lumix_offline.py validate study/experiment
```

### Step 5 - Analyze

```sh
uv run python tools/lumix_offline.py analyze study/experiment
```

The final series analysis is written to:

```text
study/experiment/analysis.csv
```

## 16. What to do if the program is interrupted

The correct action depends on where the interruption occurred.

### Case A - The series stopped cleanly between slots

Use:

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

Then resume with:

```sh
uv run python tools/lumix_acquire.py resume my_study/experiment --host 192.168.54.1
```

Expired empty slots remain `MISSED`. Future slots retain their original deadlines.

### Case B - A `.pending.json` file exists

Do not delete it manually.

Use recovery:

```sh
uv run python tools/lumix_offline.py recover my_study/experiment --host 192.168.54.1
```

### Case C - A capture journal exists

Do not send another shutter command simply because the capture result is unclear.

Use the recovery path so the existing evidence can be reconciled with camera media.

### Case D - More than one unresolved object makes ownership ambiguous

Stop and preserve the directory.

Lumix G7 Vision deliberately refuses heuristic recovery in ambiguous cases. Manual deletion or renaming can destroy the information needed to understand what happened.

## 17. Common problems

### 17.1 `req_acc timed out`

Typical symptom:

```text
LumixTimeoutError: req_acc timed out
```

The first thing to check is the connection sequence:

- is the camera in Wi-Fi remote-control mode?
- is the PC connected to the camera Wi-Fi network?
- did you start the command promptly while the camera was accepting the initial connection?
- is the expected host correct?

A timeout at the initial `req_acc` stage does not by itself indicate a bug in the Python package.

### 17.2 The setup tool receives `EOFError`

`lumix_setup.py`, `lumix_optimize.py`, and `lumix_acquire.py start` require real terminal input at specific stages.

Run them in a persistent interactive terminal such as PowerShell, a normal shell, or a terminal emulator that keeps stdin connected.

Do not replace human ROI or experiment decisions with pre-programmed fake input merely to make the command finish.

### 17.3 The acquisition tool appears to do nothing

During a time series the process may be waiting silently for the next absolute deadline.

Do not terminate it solely because no new text appears.

After completion or interruption, use:

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

### 17.4 Camera settings do not match the manifest

`lumix_acquire.py` verifies the camera before definitive series acquisition.

If ISO, aperture, shutter, white balance, or RAW+JPEG mode do not match the experiment, the program stops instead of silently changing the experimental conditions.

Correct the physical camera state deliberately, then decide whether to resume. Do not edit the manifest merely to make the error disappear.

### 17.5 `analysis.csv` is missing

The definitive experiment analysis file is generated by:

```sh
uv run python tools/lumix_offline.py analyze my_study/experiment
```

The optimization workspace has its own `analysis.csv` and `metrics.csv`. Those files describe exposure optimization, not the final experimental time series.

### 17.6 Manifest reported as stale

If local final RAW and sidecar artifacts are correct but the manifest reference or inventory index is stale, use:

```sh
uv run python tools/lumix_offline.py rebuild-manifest my_study/experiment
```

Do not manually reorder the inventory according to filenames.

### 17.7 A time point is `MISSED`

A `MISSED` slot is not necessarily a software failure.

It means that the planned time passed and there is no capture provenance owning that slot.

This can happen intentionally during an interrupted experiment. The missing observation remains visible rather than being replaced by a late capture.

### 17.8 A capture outcome is uncertain

Do not immediately rerun the same acquisition.

Preserve the journal or pending provenance and use the recovery tools. The safest assumption is that the physical photograph may already exist.

## 18. Practical rules for reproducible use

The following rules summarize the behavior the software is designed to protect.

1. Finish setup before optimizing exposure.
2. Treat zoom, framing, and focus as fixed after setup.
3. Choose ISO and aperture deliberately.
4. Let the optimizer search only shutter speed.
5. Use real RAW measurements to judge exposure.
6. Keep optimization RAWs as part of the decision record.
7. Use one definitive reference in the final sample plane.
8. Treat `series_index` as the identity of each time point.
9. Do not shift later time points to compensate for a missed one.
10. Never blindly retry a physically uncertain capture.
11. Retry download only when the camera media identity is already known.
12. Do not delete `.pending.json` or capture journals simply to make a directory look clean.
13. Validate an experiment before final analysis or archiving.
14. Rebuild the manifest index only from validated local artifacts.
15. Keep the original RAW files.

## 19. What the current version does not do

Version 0.2.0 deliberately keeps several decisions outside automatic control.

It does not automatically choose ISO.

It does not automatically choose aperture.

It does not rank configurations with a universal image-quality score.

It does not treat ordinary time-series frames as technical SNR replicas.

It does not hide missed time points by moving the schedule.

It does not guess ambiguous provenance from filenames or timestamps.

A full X-Rite/Pantone color-calibration workflow is also outside the current active development scope. The experiment reference is acquired and preserved, but a later development phase will be needed for a complete calibrated color pipeline.

## 20. Keepalive and long experiments

Lumix G7 Vision includes a connection keepalive mechanism for long camera sessions.

Short hardware tests confirmed that the keepalive worker becomes active, while the G7 itself was also observed to remain in its Wi-Fi connection state for more than 40 minutes after an initial connection even without continued application interaction.

These are two different facts:

```text
camera Wi-Fi state staying active      != proof of application keepalive
```

The definitive keepalive test should therefore be performed during a real long laboratory acquisition:

- open one camera session;
- keep that same application session alive for the duration of the experiment;
- verify that later camera reads and captures still work without a new connection;
- inspect connection state and any keepalive diagnostics at the end.

This is more meaningful than an artificial idle test because it exercises the system under the same waiting, capture, discovery, and download cycle used in practice.

## 21. Where to go next

For ordinary experimental operation, the four tools in this guide are the recommended interface.

If you need to write your own Python workflow, the `lumix_g7` package also exposes camera control, acquisition, experiment, ROI, measurement, optimizer, recovery, and analysis components.

Those programming interfaces are better treated separately from routine operation. The developer documentation should be used when the goal changes from "run an experiment" to "extend or integrate the software".

For a new user, the best learning path is therefore:

```text
1. understand the physical setup
2. complete one setup workspace
3. watch the optimizer make decisions from real RAW files
4. acquire a short time series
5. inspect status and sidecars
6. validate and analyze the experiment offline
7. only then explore the Python API
```

The purpose of Lumix G7 Vision is not to hide the experimental process behind automation. It is to automate the parts that should be repeatable while keeping the scientific choices visible to the operator.
