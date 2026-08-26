<p align="center">
  <img src="../images/user_guide_logo.png"
       alt="Lumix G7 Vision User Guide"
       width="900"></p>

# Lumix G7 Vision - User Guide

This guide explains how to conduct a complete Lumix G7 Vision experiment with the four operational tools called Setup, Optimize, Acquire, and Offline.

It focuses on practical use. The lower-level Python API, Panasonic protocol details, internal modules, and extension points belong in the separate Expert Guide.

For installation instructions and the general rationale of the project, see the [README](../README.md).

## 1. Before you start

Before starting the software workflow, stabilize the physical experiment. After Setup is completed, camera position, framing, zoom, sample plane, focus geometry, and illumination should remain unchanged unless you deliberately repeat Setup.

* **Illumination and positioning** - keep lighting stable and use a fixed sample plane.
* **Power supply** - time-series experiments require uninterrupted power. Use continuous power when possible, or a battery that can safely cover the planned duration.
* **Network initialization** - prepare the terminal command first, activate the camera Wi-Fi, connect the computer to the camera network, and run the command promptly. The default host address is `192.168.54.1`.

## 2. How the workflow and files fit together

The four tools form one chain. Information created by one stage is read by the next, so setup and acquisition parameters do not need to be re-entered manually.


```text
lumix_setup.py
        |
        v
setup/
    setup.jpg
    setup_roi.jpg
    setup.json
        |
        v
lumix_optimize.py
        |
        +--> optimize/raws/
        +--> optimize/analysis.csv
        +--> optimize/metrics.csv
        |
        v
experiment/manifest.json
        |
        v
lumix_acquire.py
        |
        +--> reference/RAW + sidecar
        +--> series/RAW + sidecar
        |
        v
updated manifest.json
        |
        v
lumix_offline.py
        |
        v
experiment/analysis.csv
```


### 2.1 Workspace structure

* **`setup/`** records the photographic geometry and ROI.
* **`optimize/`** contains the RAW files and measurements used to select a suitable acquisition exposure.
* **`experiment/`** contains the definitive experiment manifest, reference, series captures, and final time-series analysis.

### 2.2 Core files

* **`setup.json`** stores focal length, white balance in Kelvin, and ROI coordinates. It does not contain ISO, aperture, or shutter.
* **`manifest.json`** describes the experiment as a whole. It carries forward setup information and selected acquisition settings, then stores the reference, frozen series plan, and a redundant inventory of completed series RAWs.
* **Sidecar files (`.json`)** accompany every finalized RAW. A sidecar is the primary local provenance record for that RAW and stores information such as timestamps, focal length, ROI, requested settings, and explicit acquisition identity such as `series_index` or `measurement_id`.

## 3. Setup (`lumix_setup.py`)

Setup establishes the optical and spatial framework for the experiment. It applies the selected white balance, uses the center-focus action, captures a setup JPEG, reads focal length, and records the ROI.

**Command**

```sh
uv run python tools/lumix_setup.py my_study/setup --host 192.168.54.1 --white-balance-kelvin 5000
```

The parameters are:

| Argument | Required | Default | Practical meaning |
| --- | --- | --- | --- |
| `workspace` | yes | none | directory where Setup files are created |
| `--host` | no | `192.168.54.1` | camera IP address |
| `--white-balance-kelvin` | no | `5000` | Kelvin white balance to apply and record |

**Workflow**

1. **Verification** - the system prompts `Is the setup ready to start? [y/N]:`. A positive response (`y` or `yes`) allows the setup capture.
2. **ROI definition** - after inspecting `setup.jpg`, enter four integer coordinates in the order `left top right bottom`, for example `1148 862 3444 2586`.
3. **Coordinate normalization** - the software stores both pixel and normalized coordinates. This preserves the same relative ROI when setup JPEG dimensions, for example 4592 x 3448, differ slightly from the visible RAW dimensions, for example 4608 x 3464.

*Note. Repeat Setup if camera position, zoom, sample plane, focus geometry, illumination associated with the selected white balance, or ROI is changed.*

A successful Setup creates:

```text
setup/
    setup.jpg
    setup_roi.jpg
    setup.json
```

`lumix_optimize.py` reads `setup.json`. ISO, aperture, and shutter are not stored there.


At the end of Setup, the next stage reads `setup/setup.json`.

## 4. Optimize exposure (`lumix_optimize.py`)

The optimizer searches shutter duration from real RAW sensor data. ISO and aperture remain operator choices because they affect noise, depth of field, and the experimental design.

**Command**

```sh
uv run python tools/lumix_optimize.py my_study/setup my_study/optimize my_study/experiment --host 192.168.54.1 --iso 800 --aperture 8 --start-shutter 1 --max-shutter-seconds 4.0 --snr-esample 3
```

The parameters are:

| Argument | Required | Default | Practical meaning |
| --- | --- | --- | --- |
| `setup_workspace` | yes | none | completed Setup directory |
| `optimize_workspace` | yes | none | directory for optimization RAWs and CSV files |
| `experiment_root` | yes | none | new definitive experiment directory created after selection |
| `--host` | no | `192.168.54.1` | camera address |
| `--iso` | yes | none | starting ISO selected by the operator |
| `--aperture` | yes | none | starting aperture selected by the operator |
| `--start-shutter` | no | `1` | display shutter used as the search seed |
| `--max-shutter-seconds` | no | `4.0` | exclusive upper duration for shutter search; `4.0` allows values below 4 s, while `none` removes the cap |
| `--snr-esample` | no | `3` | total number of same-setting RAWs used for temporal SNR |

With `--snr-esample 3`, the selected SAFE RAW is frame 1 and only two additional replicas are captured.

**Evaluation metrics**
For each candidate configuration, a RAW file is acquired and its ROI analyzed. The main metrics are

* **RAW_EV** - a project-specific exposure offset derived from RAW sensor data. Values near zero are near the optimization target.
* **Percentiles (p99.9, p99.99)** - describe the bright end of the signal without letting one extreme pixel dominate the decision.
* **Clipped fraction** - the proportion of relevant sensor sites that have reached the upper RAW limit.
* **Sharpness** - a comparative metric that is meaningful when scene, ROI, geometry, and focus remain comparable.

**Interactive command menu**
After a measured configuration is shown, the operator chooses the next action.

* `iso N` changes the operator-selected ISO.
* `f X` changes the operator-selected aperture.
* `r` repeats the optimization cycle.
* `use` accepts the current measured configuration and creates the definitive experiment.
* `q` terminates without selecting a configuration.

The optimization workspace records how the exposure decision was reached:

```text
optimize/
    raws/
    analysis.csv
    metrics.csv
```

When you choose `use`, the tool creates the definitive experiment and writes:

```text
experiment/manifest.json
```

The manifest carries forward the setup plus the selected requested ISO, aperture, and shutter duration. The optimization RAWs and CSV files are not copied into `experiment/`, so preserve the `optimize/` directory when that history matters.


At the end of Optimize, `lumix_acquire.py` reads the selected experiment configuration from `experiment/manifest.json`.

## 5. Acquire the time series (`lumix_acquire.py`)

This tool executes the experiment on a frozen absolute timeline.

The available subcommands are `start`, `resume`, and `status`.

### 5.1 Start a new acquisition

```sh
uv run python tools/lumix_acquire.py start my_study/experiment --host 192.168.54.1 --acquisition-minutes 60 --step-minutes 10
```

The `start` parameters are:

| Argument | Required | Default | Practical meaning |
| --- | --- | --- | --- |
| `experiment_root` | yes | none | experiment created by the optimizer |
| `--host` | no | `192.168.54.1` | camera address |
| `--acquisition-minutes` | yes | none | total planned time span |
| `--step-minutes` | yes | none | interval between planned acquisitions |
| `--start-delay-minutes` | no | `0` | delay before the first planned slot |

The total span must define an integer number of equal intervals. The series includes the first slot at `t=0`. For example, 4 minutes with a 2-minute step produces planned slots at 0, 2, and 4 minutes.

Check status without connecting to the camera:

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

Resume a cleanly interrupted series:

```sh
uv run python tools/lumix_acquire.py resume my_study/experiment --host 192.168.54.1
```

`status` takes only `experiment_root` and does not connect to the camera.

`resume` takes `experiment_root` plus optional `--host`. It uses the original frozen plan and does not create a new timeline.

**Execution sequence**

1. **Reference acquisition** - place the reference target in the final sample plane and confirm `Is the reference target ready for capture? [y/N]:`. If a valid reference already exists, the workflow reuses it and does not ask for another reference capture. The current 0.2.x workflow records the reference but does not yet derive or apply an experiment-wide X-Rite/Pantone color-correction profile.
2. **Sample placement** - remove the reference target, place the experimental samples without altering geometry, and confirm `Are the experimental samples ready? [y/N]:`.
3. **Absolute timeline** - acquisitions are bound to fixed planned times. A late capture does not shift later slots, so timing drift does not accumulate.

For the y/n confirmations, `y` and `yes` continue. `n`, `no`, or Enter abort. Unrecognized answers are not treated as consent.

### 5.2 Slot status and identity

Every time point is assigned an integer `series_index`. Identity is explicitly coded in the sidecar and is never inferred from heuristics like nearest timestamp or filename.

The possible states are

* `COMPLETE` means that a valid RAW and sidecar are finalized.
* `MISSED` means that the planned time expired without a finalized acquisition.
* `FUTURE` means that the planned time has not yet occurred.
* `UNRESOLVED` means that incomplete capture provenance exists and recovery is required.

After acquisition, the Offline tool reads the manifest, finalized RAW files, sidecars, and any persisted recovery provenance.

## 6. Offline operations (`lumix_offline.py`)

`validate`, `analyze`, and `rebuild-manifest` are camera-free. `recover` is the exception because it may reconnect to the camera either to resolve a capture journal against the current media listing or to complete the download of an already identified RAW.

**Subcommands**
`validate`, `analyze`, and `rebuild-manifest` take an experiment root.

`recover` can take either an experiment root or a standalone recoverable acquisition directory such as `optimize/raws`.

Only `recover` also accepts

```text
--host
--download-attempts
```

`validate`, `analyze`, and `rebuild-manifest` do not accept camera options.


* **`validate`** verifies the internal consistency of the experiment and local artifacts. It performs no write operations.
  
  ```sh
  uv run python tools/lumix_offline.py validate my_study/experiment
  ```
* **`analyze`** validates the dataset, then computes and atomically writes `experiment/analysis.csv`. The file contains one row per `COMPLETE` slot, sorted by `series_index`; missing slots do not generate placeholder rows.
  
  ```sh
  uv run python tools/lumix_offline.py analyze my_study/experiment
  ```
* **`rebuild-manifest`** rebuilds the redundant reference and inventory indexes of an existing manifest from validated local RAW and sidecar artifacts. It does not recreate a lost manifest or invent setup, acquisition settings, or the series plan.
  
  ```sh
  uv run python tools/lumix_offline.py rebuild-manifest my_study/experiment
  ```

### 6.1 Recover an incomplete acquisition

If an acquisition is interrupted (e.g., network failure post-shutter command), the software leaves a temporary trace (a capture journal or a `.pending.json` file). The system explicitly prohibits blind re-execution of a shutter command to avoid duplicate acquisitions.

To recover an experiment state when persisted provenance identifies one unambiguous target, use:

```sh
uv run python tools/lumix_offline.py recover my_study/experiment --host 192.168.54.1
```

To recover a standalone optimization RAW directory, use:

```sh
uv run python tools/lumix_offline.py recover my_study/optimize/raws --host 192.168.54.1
```

`--download-attempts` controls retries of the same known download and defaults to `3`. Recovery never repeats the physical capture.

*`recover` resolves the result of an already-attempted capture or download. `resume` continues future slots of an existing series plan. Recovery never means taking the photograph again.*

## 7. Understand the output files

The workflow produces three different CSV files. They have different meanings and should not be treated as interchangeable.

| File                      | Generator                  | Row Definition                | Purpose                                                    |
|:------------------------- |:-------------------------- |:----------------------------- |:---------------------------------------------------------- |
| `optimize/analysis.csv`   | `lumix_optimize.py`        | One selected optimization RAW | Granular RAW diagnostics during exposure search.           |
| `optimize/metrics.csv`    | `lumix_optimize.py`        | One configuration + SNR group | Evaluate exposure viability and Temporal SNR*.             |
| `experiment/analysis.csv` | `lumix_offline.py analyze` | One `COMPLETE` time point     | Final dataset for downstream biological/physical analysis. |

*\*Temporal SNR is computed only from deliberate same-setting replicas during optimization. Experimental time-series frames are excluded because the sample may genuinely change between time points.*

### 7.1 Interpret the analysis data

* **Bayer channels** are kept as `R`, `G1`, `G2`, and `B`. The two green sites remain distinct because they occupy different physical positions in the sensor pattern.
* **Black and white levels** come from RAW metadata and define the baseline and upper range used for normalization.
* **Verification fields** such as `iso_matches`, `shutter_matches`, and `acquisition_settings_match` compare requested settings with the metadata recorded in the RAW.

## 8. Panasonic G7 reference

The following values were established for the Panasonic Lumix DMC-G7 running firmware D2.80. Lens-dependent restrictions still apply.

### 8.1 ISO

Known values are:

```text
200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500,
3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600, auto
```

Requests for ISO 100, 125, and 160 resolve to ISO 200 on the tested G7.

The optimizer CLI requires a numeric operator-selected ISO. `auto` belongs to the lower-level camera capability and is not used as an optimizer choice.

### 8.2 White balance

The operational Setup tool accepts a Kelvin white balance from 2500 K to 10000 K in 100 K increments. Presets and the complete reference are summarized later in this section.

### 8.3 Reachable focus coordinates

The Panasonic protocol uses a 0-1000 integer coordinate system with center at 500,500. On the tested G7, the practically reachable region was approximately:

* **X-axis** - 296 to 703
* **Y-axis** - 278 to 721

### 8.4 Shutter-speed reference

The G7 uses display notation and Panasonic raw values. A display value without `s` is reciprocal notation, so `2` means 1/2 s while `2s` means 2 seconds.

| Display | Exposure time | Panasonic raw |
| --- | --- | --- |
| `4000` | 1/4000 s | `3072/256` |
| `3200` | 1/3200 s | `2987/256` |
| `2500` | 1/2500 s | `2902/256` |
| `2000` | 1/2000 s | `2816/256` |
| `1600` | 1/1600 s | `2731/256` |
| `1300` | 1/1300 s | `2646/256` |
| `1000` | 1/1000 s | `2560/256` |
| `800` | 1/800 s | `2475/256` |
| `640` | 1/640 s | `2390/256` |
| `500` | 1/500 s | `2304/256` |
| `400` | 1/400 s | `2219/256` |
| `320` | 1/320 s | `2134/256` |
| `250` | 1/250 s | `2048/256` |
| `200` | 1/200 s | `1963/256` |
| `160` | 1/160 s | `1878/256` |
| `125` | 1/125 s | `1792/256` |
| `100` | 1/100 s | `1707/256` |
| `80` | 1/80 s | `1622/256` |
| `60` | 1/60 s | `1536/256` |
| `50` | 1/50 s | `1451/256` |
| `40` | 1/40 s | `1366/256` |
| `30` | 1/30 s | `1280/256` |
| `25` | 1/25 s | `1195/256` |
| `20` | 1/20 s | `1110/256` |
| `15` | 1/15 s | `1024/256` |
| `13` | 1/13 s | `939/256` |
| `10` | 1/10 s | `854/256` |
| `8` | 1/8 s | `768/256` |
| `6` | 1/6 s | `683/256` |
| `5` | 1/5 s | `598/256` |
| `4` | 1/4 s | `512/256` |
| `3.2` | 1/3.2 s | `427/256` |
| `2.5` | 1/2.5 s | `342/256` |
| `2` | 1/2 s | `256/256` |
| `1.6` | 1/1.6 s | `171/256` |
| `1.3` | 1/1.3 s | `86/256` |
| `1` | 1 s | `0/256` |
| `1.3s` | 1.3 s | `-85/256` |
| `1.6s` | 1.6 s | `-170/256` |
| `2s` | 2 s | `-256/256` |
| `2.5s` | 2.5 s | `-341/256` |
| `3.2s` | 3.2 s | `-426/256` |
| `4s` | 4 s | `-512/256` |
| `5s` | 5 s | `-682/256` |
| `6s` | 6 s | `-768/256` |
| `8s` | 8 s | `-853/256` |
| `10s` | 10 s | `-938/256` |
| `13s` | 13 s | `-1024/256` |
| `15s` | 15 s | `-1109/256` |
| `20s` | 20 s | `-1194/256` |
| `25s` | 25 s | `-1280/256` |
| `30s` | 30 s | `-1365/256` |
| `40s` | 40 s | `-1450/256` |
| `50s` | 50 s | `-1536/256` |

The tested G7 physically applies at most 1/4000 s through this control path. Known faster values are rejected because the camera can acknowledge them while remaining clamped at 1/4000 s.

Long exposures above 1 second use signed Panasonic values. For example

```text
2 s -> -256/256
```

The camera may report the same 16-bit pattern as `65280/256`; the library normalizes that representation.

Bulb is outside the current operational workflow.

### 8.5 Aperture reference

Known Panasonic aperture keys are

| Aperture | Raw key | Panasonic value |
| --- | --- | --- |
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

These are protocol values. The mounted lens and focal length determine the aperture range that can actually be applied.

### 8.6 Picture quality

Known quality values are

```text
fine
standard
raw_fine
raw_standard
raw
```

The controlled scientific workflow requires RAW availability.

### 8.7 White-balance presets

Known presets are

```text
auto
daylight
cloudy
shade
halogen
flash
```

The tested Kelvin range is

```text
2500 K to 10000 K
```

with 100 K increments.

The operational Setup tool uses Kelvin white balance and hides the camera-specific write sequence from the user.

## 9. What to do after an interruption

Use the correct recovery path so that an interruption does not change the meaning of the experiment.

**Condition A - clean interruption between slots**
If the system halts while idle between planned captures:

1. Check status with `uv run python tools/lumix_acquire.py status my_study/experiment`.
2. Resume with `uv run python tools/lumix_acquire.py resume my_study/experiment --host 192.168.54.1`.
   Expired empty slots remain `MISSED`, while future slots retain their original planned timestamps.

**Condition B - unresolved provenance (`.pending.json` or journal exists)**
If the software halts during capture or download, temporary provenance records may leave the acquisition unresolved. Do not delete these files manually or force a new capture.

1. Run recovery with `uv run python tools/lumix_offline.py recover my_study/experiment --host 192.168.54.1`.
2. Once recovery has resolved the incomplete acquisition and the experiment is clean, use `resume` if future slots remain.

**Condition C - optimization download failure**
If an interruption occurs during the optimization phase, run recovery directly on the sub-directory:
`uv run python tools/lumix_offline.py recover my_study/optimize/raws --host 192.168.54.1`

**Condition D - ambiguous recovery**
If `recover` cannot identify one unambiguous camera media item, it stops and preserves the evidence. Do not manipulate filenames or inventory records to bypass this safeguard; inspect the dataset manually.


## 10. Practical safety rules

Keep these rules in mind during real experiments:

- do not blindly repeat an uncertain physical capture;
- do not move the camera or zoom after Setup;
- keep ISO and aperture deliberate operator choices;
- preserve RAW files together with their sidecars;
- do not invent or renumber `series_index`;
- let `MISSED` remain missing;
- do not use ordinary time-series frames as temporal-SNR replicas;
- preserve the Setup and Optimize workspaces when the experimental history matters.

## 11. Common problems

### 11.1 Initial connection times out

Check that the camera is in Wi-Fi remote-control mode, the computer is connected to the camera network, the host is correct, and the command was started promptly.

### 11.2 A requested setting does not match the RAW

The G7 can acknowledge a request even when the physical setting is clamped or otherwise differs. The RAW metadata are therefore checked separately.

Do not treat a camera `ok` response as proof that the requested value was physically applied.

### 11.3 The optimizer finds no suitable shutter

Check the operator-selected ISO and aperture, the illumination, and `--max-shutter-seconds`. Change ISO or aperture deliberately rather than forcing the search to accept an unsuitable result.

### 11.4 Acquisition appears idle

The program may simply be waiting for the next absolute deadline. Silence between slots is normal.

### 11.5 `analysis.csv` is missing

Generate it with

```sh
uv run python tools/lumix_offline.py analyze my_study/experiment
```

### 11.6 A slot is `UNRESOLVED`

Run recovery before attempting to resume the series.

## 12. Complete workflow example

Assume a study directory

```text
my_study/
```

Run Setup

```sh
uv run python tools/lumix_setup.py my_study/setup --host 192.168.54.1 --white-balance-kelvin 5000
```

Run Optimize with operator-selected ISO 800 and f/8

```sh
uv run python tools/lumix_optimize.py my_study/setup my_study/optimize my_study/experiment --host 192.168.54.1 --iso 800 --aperture 8 --start-shutter 1 --max-shutter-seconds 4.0 --snr-esample 3
```

When the measured configuration is acceptable, type

```text
use
```

Start a 60-minute time series with one planned frame every 10 minutes

```sh
uv run python tools/lumix_acquire.py start my_study/experiment --host 192.168.54.1 --acquisition-minutes 60 --step-minutes 10
```

Check status

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

If necessary, recover an unresolved capture or download

```sh
uv run python tools/lumix_offline.py recover my_study/experiment --host 192.168.54.1
```

Validate

```sh
uv run python tools/lumix_offline.py validate my_study/experiment
```

Analyze

```sh
uv run python tools/lumix_offline.py analyze my_study/experiment
```

The main downstream time-series table is

```text
my_study/experiment/analysis.csv
```

Use the [Expert Guide](EXPERT_GUIDE.md), rather than this User Guide, when you need the Python primitives, internal schemas, Panasonic protocol behavior, implementation details, or extension architecture.

