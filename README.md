# Lumix G7 Vision

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="images/logo.png">
    <img src="images/logo.png" alt="Lumix G7 Vision logo" width="620">
  </picture>
</p>



Lumix G7 Vision is a Python toolkit for using a Panasonic Lumix DMC-G7 in controlled computer vision experiments.

The project connects camera programming with experimental image acquisition. It helps the operator prepare a fixed photographic setup, choose an exposure from real RAW measurements, acquire a reference and a time series, preserve the identity and timing of every image, and analyze the experiment later.

The central idea is simple:

> **In controlled computer vision, image acquisition is part of the measurement.**

If software will later compare color, texture, brightness, shape, or other image features, changes between photographs should reflect the object being studied as much as possible. They should not be caused by an unnoticed change in zoom, focus, white balance, exposure, analysis area, or acquisition timing.

Lumix G7 Vision was created to make these acquisition conditions explicit and reproducible.

The project has been developed and hardware-tested with a **Panasonic Lumix DMC-G7 running firmware D2.80**. Other Panasonic cameras or firmware versions may behave differently. This project is not affiliated with Panasonic.

## 1. Why camera control matters for computer vision

A computer vision workflow is often described as if it begins when an image is loaded into software. In an experiment, it begins earlier.

Suppose a sample is photographed repeatedly while it changes over time. A later algorithm may detect changes in pixel intensity, color, texture, shape, or spatial patterns. Those measurements are meaningful only if the photographic conditions are sufficiently controlled for the purpose of the experiment.

For this reason, Lumix G7 Vision treats several camera choices as part of the experimental method:

- camera position and framing;
- focal length and focus;
- white balance;
- region of interest, or ROI;
- ISO and aperture chosen by the operator;
- shutter speed selected from real RAW measurements;
- acquisition timing;
- the identity and history of every RAW file.

Stable camera settings do not replace controlled illumination. They complement it. A controlled imaging experiment normally requires both a stable acquisition environment and a camera that does not silently change important parameters between time points.

Lumix G7 Vision therefore does more than send commands to a camera. It connects those commands to the files and metadata needed to understand how each experimental image was produced.

## 2. The workflow at a glance

The recommended workflow has four stages:

```text
SETUP  ->  OPTIMIZE  ->  ACQUIRE  ->  OFFLINE
```

Each stage has one operational tool:

| Stage    | Tool                      | Purpose                                                                                                     |
| -------- | ------------------------- | ----------------------------------------------------------------------------------------------------------- |
| Setup    | `tools/lumix_setup.py`    | Define the fixed photographic geometry, white balance, focal length, and ROI.                               |
| Optimize | `tools/lumix_optimize.py` | Keep ISO and aperture under operator control and search for a suitable shutter speed using real RAW images. |
| Acquire  | `tools/lumix_acquire.py`  | Capture a reference and a time series on a fixed timeline.                                                  |
| Offline  | `tools/lumix_offline.py`  | Validate, analyze, rebuild manifest indexes, or recover incomplete file transfers.                          |

These tools are connected. The output of one stage becomes part of the input to the next:

```text
lumix_setup.py
    |
    v
setup/setup.json
    |
    v
lumix_optimize.py
    |
    +--> optimize/analysis.csv
    +--> optimize/metrics.csv
    |
    v
experiment/manifest.json
    |
    v
lumix_acquire.py
    |
    +--> reference/RAW + sidecar JSON
    +--> series/RAW + sidecar JSON
    +--> updated manifest.json
    |
    v
lumix_offline.py
    |
    v
experiment/analysis.csv
```

The files are not only outputs. They carry the experimental choices forward so that the operator does not have to re-enter them at every stage.

For a detailed, step-by-step explanation of every command and parameter, see the [User Guide](docs/USER_GUIDE.md).

## 3. What each stage contributes

### 3.1 Setup fixes the photographic geometry

`lumix_setup.py` is used when the camera, target, illumination, framing, zoom, and focus have been arranged for the experiment.

The tool captures a setup JPEG, reads the focal length, stores the selected white balance, and asks the operator to define the ROI that will later be measured in the RAW images.

A completed setup contains:

```text
setup/
    setup.jpg
    setup_roi.jpg
    setup.json
```

`setup.json` stores:

```text
focal_length_mm
white_balance_kelvin
roi
```

It deliberately does not store ISO, aperture, or shutter speed. Those belong to the acquisition configuration chosen in the next stage.

### 3.2 Optimize chooses shutter from real RAW measurements

`lumix_optimize.py` reads the completed setup.

The operator chooses **ISO** and **aperture**. Lumix G7 Vision does not optimize them automatically because they are experimental and optical choices. ISO affects noise and amplification; aperture affects depth of field and diffraction.

The software searches only the **shutter speed**. It does this by acquiring real RAW photographs at supported G7 shutter settings and measuring the sensor data inside the ROI.

The optimization workspace records how the decision was made:

```text
optimize/
    raws/
    analysis.csv
    metrics.csv
```

`metrics.csv` contains the compact measurements used to evaluate the exposure, including RAW exposure information, clipping, sharpness, and temporal SNR when deliberate same-setting replicas are acquired.

`analysis.csv` contains more detailed information about the measured optimization RAW, including requested settings, settings read from the RAW metadata, ROI measurements, full-frame measurements, and sharpness.

When the operator accepts a configuration, the tool creates the experiment and writes the selected settings to:

```text
experiment/manifest.json
```

The manifest then contains both the setup information and the final acquisition configuration:

```text
setup:
    focal_length_mm
    white_balance_kelvin
    roi

acquisition:
    iso
    aperture
    shutter_seconds
```

### 3.3 Acquire runs the experiment on a fixed timeline

`lumix_acquire.py` reads the experiment manifest. The operator does not re-enter the selected ISO, aperture, shutter speed, ROI, or focal length.

The tool first acquires the reference image, then creates and executes the time-series plan.

A typical experiment becomes:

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
        ...
```

Each normal time-series frame has an explicit `series_index`. This is the identity of its planned position in the experiment.

The timeline is absolute. If the experiment was planned for 0, 10, 20, and 30 minutes, a delay does not move the later time points. A slot that is no longer valid becomes `MISSED` instead of being silently acquired late.

This distinction is important when images will later be interpreted as observations of a process changing with time.

### 3.4 Offline checks and analyzes the completed experiment

`lumix_offline.py` works with data that have already been acquired.

It provides four commands:

| Command            | What it does                                                                                                                                                             |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `validate`         | Checks whether manifest, RAW files, sidecars, and series state are internally consistent.                                                                                |
| `analyze`          | Creates or replaces `experiment/analysis.csv` from the completed series frames.                                                                                          |
| `rebuild-manifest` | Rebuilds the redundant reference and inventory indexes of an existing manifest from valid files.                                                                         |
| `recover`          | Resolves an incomplete acquisition or download when recoverable provenance is present. This command can reconnect to the camera if the RAW still needs to be downloaded. |

The name `offline` refers to post-acquisition work, but `recover` is the exception: it may require the camera because recovery can involve completing a download. It never repeats a physical capture.

If an analysis itself is interrupted, there is no special resume state. Run `analyze` again. The analysis is reconstructed from the RAW files and their sidecars.

## 4. How information is stored

Lumix G7 Vision separates information according to what it describes.

### `setup.json`

Describes the approved photographic setup:

- focal length;
- white balance;
- ROI and its image geometry.

### `manifest.json`

Describes the experiment as a whole:

- experiment identity;
- setup information;
- selected ISO, aperture, and shutter speed;
- reference file;
- time-series plan;
- a redundant inventory of acquired series files.

### RAW sidecar `.json`

Each acquired RAW has a JSON file with the same stem, for example:

```text
DO1000409.RW2
DO1000409.json
```

The sidecar describes that individual acquisition. It stores information such as the requested camera settings, focal length, ROI, capture timestamp, and `series_index` when the RAW belongs to the time series.

The sidecar is the primary per-RAW provenance record. The manifest inventory is a convenient index, not a replacement for the sidecar.

### CSV files

There are two different stages where an `analysis.csv` can appear:

- `optimize/analysis.csv` describes the detailed RAW measurements made while evaluating the optimization result;
- `experiment/analysis.csv` contains one row for each `COMPLETE` time point in the final experimental series.

`optimize/metrics.csv` is a compact summary of the exposure and SNR measurements used during optimization.

The User Guide explains these files and their columns in detail.

## 5. Installation

Lumix G7 Vision requires **Python 3.11 or newer**.

The project uses `uv` for its development environment and dependency management.

For the complete workflow from the source tree:

```sh
uv sync --locked --all-extras
```

The core library depends on `requests`.

Optional groups provide:

```text
analysis  -> rawpy, numpy
operator  -> pillow
```

The Python distribution is named:

```text
lumix-g7-vision
```

while the package is imported as:

```python
import lumix_g7
```

### Version 0.2.0 and the four tools

In version 0.2.0, the four operational tools are source-tree scripts. They are included in the source distribution, but they are not installed as command-line entry points by the wheel.

For the full workflow, use a cloned repository or the source distribution and run the scripts from `tools/`.

Installing the wheel provides the `lumix_g7` Python library.

## 6. Camera preparation

The tested camera is:

- Panasonic Lumix DMC-G7;
- firmware D2.80;
- Wi-Fi remote-control mode;
- physical exposure dial used in manual mode during development and validation.

The default address is:

```text
192.168.54.1
```

The initial remote-control connection is time-sensitive on the tested G7. A practical sequence is:

1. prepare the command on the computer;
2. activate Wi-Fi remote control on the G7;
3. connect the computer to the camera Wi-Fi network;
4. run the command promptly.

The project assumes that the physical imaging conditions have also been prepared for controlled acquisition. In particular, illumination, camera position, sample plane, framing, zoom, and focus should be appropriate for the experiment before the time series begins.

## 7. Quick start

This section shows the complete chain with minimal explanation. The User Guide explains every argument and every interactive prompt.

Assume a study directory containing three workspaces:

```text
my_study/
    setup/
    optimize/
    experiment/
```

### Step 1 - Setup

```sh
uv run python tools/lumix_setup.py my_study/setup \
    --host 192.168.54.1 \
    --white-balance-kelvin 5000
```

The tool guides the operator through the setup image and ROI selection.

### Step 2 - Optimize

Example with ISO 800 and f/8 selected by the operator:

```sh
uv run python tools/lumix_optimize.py \
    my_study/setup \
    my_study/optimize \
    my_study/experiment \
    --host 192.168.54.1 \
    --iso 800 \
    --aperture 8 \
    --start-shutter 1 \
    --max-shutter-seconds 4.0 \
    --snr-esample 3
```

The tool measures real RAW images and proposes a shutter setting. The operator can accept the measured configuration or change ISO/aperture manually and measure again.

### Step 3 - Acquire

Example: acquire from time 0 to 60 minutes, with one planned time point every 10 minutes:

```sh
uv run python tools/lumix_acquire.py start \
    my_study/experiment \
    --host 192.168.54.1 \
    --acquisition-minutes 60 \
    --step-minutes 10
```

The start command first asks for the reference target and then for the experimental samples.

Check the series state without connecting to the camera:

```sh
uv run python tools/lumix_acquire.py status my_study/experiment
```

Continue an interrupted series using the original plan:

```sh
uv run python tools/lumix_acquire.py resume \
    my_study/experiment \
    --host 192.168.54.1
```

`resume` does not move the planned timeline and does not repeat slots that are already complete.

### Step 4 - Validate and analyze

```sh
uv run python tools/lumix_offline.py validate my_study/experiment
```

```sh
uv run python tools/lumix_offline.py analyze my_study/experiment
```

The second command creates:

```text
my_study/experiment/analysis.csv
```

Only `COMPLETE` time points enter this final series table. `MISSED`, `FUTURE`, and unresolved slots are not converted into invented measurements.

## 8. Scientific safeguards built into the workflow

Several rules are deliberately conservative.

### ISO and aperture remain operator choices

The software does not automatically search ISO or aperture. They can affect the scientific and optical character of the image, not only its brightness.

### Shutter is searched on the camera's real discrete settings

The optimizer does not invent arbitrary continuous shutter values. It works with settings the G7 can actually apply.

### Requested settings are checked against RAW metadata

A camera command being accepted is not enough to prove that the requested value was physically applied. Lumix G7 Vision records both the requested settings and the settings decoded from the RAW metadata and can report whether they match.

### ROI geometry survives the JPEG to RAW size difference

The setup JPEG and visible RAW sensor area have slightly different dimensions. The ROI is therefore stored with normalized coordinates and mapped to the RAW geometry rather than copied as fixed pixel coordinates.

### Time points are never identified by filename order

A frame belongs to a time-series slot because its sidecar contains an explicit `series_index`. The project does not infer experimental identity from filenames, timestamps, media-list order, or nearest-time matching.

### Missing time points remain missing

A late resume does not shift the experiment forward. If a planned slot has expired without a valid acquisition, it is `MISSED`.

### An uncertain capture is not automatically repeated

A timeout after the shutter command may mean that the camera took the photograph but the computer did not receive the confirmation. Repeating the physical capture could create an unnoticed duplicate.

Lumix G7 Vision therefore distinguishes:

```text
capture may have happened  -> do not repeat blindly
file download failed       -> the same known file may be downloaded again
```

Recovery information is preserved so that the system can reconcile an incomplete state without inventing a new capture.

### Temporal SNR uses deliberate technical replicas

Temporal SNR is measured from multiple RAW images taken deliberately at the same settings and under the same scene conditions during optimization.

Normal time-series frames are not used as SNR replicas. A sample may genuinely change between two time points, so treating those frames as technical replicas would mix camera noise with the phenomenon being studied.

## 9. RAW measurements in one paragraph

The optimizer works directly with sensor data rather than relying on the appearance of a processed JPEG.

It examines the red, two green, and blue positions of the Bayer sensor pattern inside the ROI. It uses high percentiles of the green data to judge exposure, checks how many values are near saturation, computes a comparative sharpness metric, and can estimate temporal SNR from deliberate same-setting replicas.

A quantity called `RAW_EV` summarizes how the measured RAW exposure differs from the project's target. The exact calculations and interpretation of every metric are explained in the User Guide. The README intentionally does not reproduce the full measurement reference.

## 10. The Python library

The four tools are the recommended way to run the complete experimental workflow, but the lower-level library is also public.

A minimal connection example is:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode)
    print(state.battery)
```

The public package also exposes typed representations of camera state, settings, media resources, lens information, connection state, and package-specific exceptions.

The camera-control layer includes operations for settings, focus, capture, media discovery, and download. Higher-level modules implement acquisition, experiment state, recovery, ROI handling, RAW measurements, optimization, and analysis.

The detailed Python API belongs in developer-oriented documentation rather than in this README.

## 11. Testing and hardware validation

Version 0.2.0 has an offline test suite of **1193 tests**, including tests that use real Panasonic G7 JPEG and RW2 fixtures distributed with the source package.

Hardware validation on a Panasonic DMC-G7 D2.80 has covered the main operational path:

- connection, state, settings, media listing, and clean close;
- confirmed physical capture, discovery, RAW download, and RAW decoding;
- pending provenance recovery and sidecar finalization;
- `lumix_setup.py` with real JPEG, focal length, ROI, and `setup.json`;
- `lumix_optimize.py` with real shutter search and deliberate temporal-SNR replicas;
- `lumix_acquire.py` with a reference and a real time series;
- interruption and `resume`, including a deliberately `MISSED` slot while preserving the original timeline.

A separate long-duration application-level keepalive test is still intended during a real laboratory acquisition. The camera Wi-Fi connection itself has been observed to remain active for more than 40 minutes after the first connection even without an active application session, so Wi-Fi persistence and library keepalive behavior are treated as separate questions.

## 12. Current scope

Lumix G7 Vision currently focuses on controlled still-image experiments with the Panasonic DMC-G7.

Version 0.2.0 includes:

- Wi-Fi camera control;
- RAW + JPEG setup workflow;
- ROI definition;
- operator-selected ISO and aperture;
- automatic shutter search from RAW measurements;
- RAW exposure and clipping measurements;
- comparative sharpness measurement;
- deliberate temporal-SNR measurement;
- reference acquisition;
- absolute time-series planning;
- explicit `series_index` identity;
- status and resume support;
- recovery of incomplete acquisition/download state;
- offline validation and analysis;
- real G7 fixtures for reproducible tests.

The following are deliberately outside the current active scope:

- automatic optimization of ISO or aperture;
- automatic scientific ranking based on sharpness;
- X-Rite/Pantone color calibration;
- video workflows;
- live-view computer vision;
- Bulb exposure;
- broad support for Panasonic camera models other than the tested G7;
- treating normal time-series frames as technical SNR replicas.

Color calibration is deliberately reserved for a later development phase rather than being part of the 0.2.0 acquisition workflow.

## 13. Project structure

The main repository areas are:

```text
src/lumix_g7/     Python library
tools/            four operational workflow tools
tests/            automated tests
tests/fixtures/   real G7 JPEG/RW2 test files
docs/             user and developer documentation
images/           project artwork
```

The wheel contains the `lumix_g7` Python package. The source distribution also contains the tools, tests, real fixtures, images, and documentation.

## 14. Documentation

Start here for the project overview, then continue with:

- [User Guide](docs/USER_GUIDE.md) - complete operational workflow, every tool parameter, examples, file flow, troubleshooting, and Panasonic G7 reference tables.
- Developer documentation - architecture and Python API documentation will be maintained separately from the operator workflow.

The User Guide is intentionally more detailed than this README. It explains not only what command to run, but what each argument means, what files are created, where the parameters are stored, and how the output of one stage enters the next.

## 15. Where the project started - version 0.1.0

Lumix G7 Vision did not begin as a complete experimental imaging workflow. Its first public stage was [`lumix-g7-control`](https://github.com/rmoscetti/lumix-g7-control), released as version 0.1.0.

Version 0.1.0 was an experimental Python library focused on learning, testing, and stabilizing the Panasonic DMC-G7 Wi-Fi interface. Its main question was simple: **can a computer control this camera reliably enough to build reproducible software on top of it?**

That version already provided the foundations that the present project still uses:

- opening and closing a remote-control session;
- a background `getstate` keepalive;
- reading camera state, capabilities, menus, and lens information;
- setting ISO, shutter speed, aperture, picture quality, and white balance;
- setting white balance by Kelvin temperature;
- positioning the focus area and triggering one-shot autofocus;
- triggering a single photograph;
- discovering new media on the camera and downloading it over Wi-Fi.

It was intentionally a camera-control library, not yet a complete computer vision acquisition system. It did not include the setup, RAW exposure optimization, experiment manifest, explicit time-series identity, recovery model, offline analysis, or the four-tool workflow that now define Lumix G7 Vision.

The original 0.1.0 scope also explicitly left out video control, live-view streaming, Bulb exposure, custom white-balance slots and fine adjustment, and MF-assist display control.

The transition from 0.1.0 to 0.2.0 therefore represents more than a rename. The project moved from:

```text
computer -> camera control
```

to:

```text
computer -> controlled acquisition -> traceable experiment -> computer vision data
```

The Python import name remains `lumix_g7`, but the distribution and project identity are now `lumix-g7-vision`.

## 16. Future directions

The following features are not part of version 0.2.0. They describe possible extensions of the present acquisition workflow while preserving a basic rule of Lumix G7 Vision: the original RAW files and their provenance remain the primary experimental record, while corrected, cropped, detected, or segmented images are reproducible derived products.

These ideas do not all require the same amount of development. A reasonable order of feasibility is shown below. The ranking refers to implementation effort and the amount of new scientific validation required, not to scientific importance.

| Feasibility order | Future feature                    | Expected difficulty  | Why                                                                                                                                                                                                     |
| ----------------- | --------------------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1                 | Detailed User Guide               | Very low             | The operational workflow is now stable enough to document step by step, including every tool, parameter, file, output, and recovery path.                                                               |
| 2                 | Detailed Expert Guide             | Low                  | The package architecture, public API, protocol behavior, provenance rules, recovery model, RAW analysis, tests, and design decisions are already defined and can be documented systematically.          |
| 3                 | ROI cropping                      | Low                  | The ROI is already defined, normalized, stored, and transferred correctly between JPEG and RAW geometries.                                                                                              |
| 4                 | Object bounding-box detection     | Low to moderate      | Controlled lighting, fixed geometry, and a known ROI make object localization much easier than in unconstrained images. Simple computer vision methods can be tested before introducing trained models. |
| 5                 | Experiment-wide color calibration | Moderate             | The workflow already includes a reference capture, but a correction model must be derived, validated, stored, and applied consistently without altering the original RAW files.                         |
| 6                 | Semantic segmentation             | Moderate to high     | Pixel-level segmentation requires a reliable method and, for CNN-based approaches, representative annotated images for training and validation.                                                         |
| 7                 | Agentic camera control            | High and exploratory | The camera API already provides a deterministic foundation, but an agentic layer must also preserve capture safety, provenance, frozen timing, and explicit operator control.                           |

This order is not a strict development schedule. For example, color calibration may be implemented before object detection if it becomes scientifically necessary for a particular experiment. The table instead indicates which extensions can most naturally build on information that Lumix G7 Vision already stores today.

### 16.1 Detailed User Guide

A complete User Guide is planned as the practical companion to the README. It should be written for students, researchers, and first-time users who may understand the scientific goal of an experiment without already knowing the camera protocol, the internal Python architecture, or the meaning of every command-line option.

The guide should explain the complete workflow as a connected sequence rather than as four independent programs:

```text
setup
    -> setup.json
        -> optimize
            -> metrics.csv / analysis.csv
            -> experiment/manifest.json
                -> acquire
                    -> reference RAW + sidecar
                    -> series RAW + sidecars
                    -> updated manifest.json
                        -> offline validation and analysis
```

For each tool, the User Guide should describe:

- what the tool is for;
- what must already exist before it is run;
- the complete command syntax;
- every positional and optional parameter;
- what each parameter means in experimental practice;
- a complete worked example;
- what the user should expect to see while the command is running;
- which camera settings are read, changed, or preserved;
- which files are created or updated;
- where important parameters are stored;
- which output becomes the input of the next stage;
- what to do if the operation is interrupted or fails.

The guide should also retain the practical Panasonic G7 reference material already established during development, including the supported ISO values, shutter-speed table, aperture table, white-balance options, picture-quality settings, focus behavior, slot states, and main error conditions. These tables are useful not only as reference material, but also as teaching material because they show how photographic concepts are represented by the camera protocol.

Particular attention should be given to files such as `setup.json`, `manifest.json`, RAW sidecars, `metrics.csv`, and the two different `analysis.csv` files. A user should be able to understand not only where a parameter is stored, but also why it belongs there and which later stage reads it.

### 16.2 Detailed Expert Guide

A second, equally detailed guide is planned for advanced users, developers, and researchers who want to understand or extend Lumix G7 Vision beyond the standard workflow.

This guide should explain the system from the inside while preserving the same educational style. It should not assume that the reader already knows the Panasonic CGI protocol, provenance design, RAW sensor analysis, or recovery logic.

Topics should include:

- package architecture and module responsibilities;
- the public Python API and how the four operational tools use it;
- Panasonic G7 connection, settings, media discovery, and download behavior;
- why physical capture is treated as a non-idempotent operation;
- the distinction between a confirmed, failed, and uncertain capture;
- journal, pending provenance, final sidecar, and recovery states;
- experiment planning, absolute timelines, `series_index`, `MISSED`, and resume semantics;
- the distinction between authoritative per-RAW provenance and the redundant manifest index;
- RAW decoding, CFA sites, normalization, percentiles, clipping, RAW_EV, sharpness, and temporal SNR;
- how ROI coordinates move safely from JPEG geometry to RAW geometry;
- test strategy, synthetic tests, real Panasonic G7 fixtures, and hardware validation;
- design invariants that future code must preserve;
- extension points for color calibration, cropping, object detection, segmentation, and agentic control.

The purpose of the Expert Guide should be more than documenting functions. It should explain the reasons behind the architecture so that future contributors understand which behaviors are deliberate scientific or safety constraints and which parts can be changed freely.

### 16.3 ROI cropping

The ROI is currently used as a defined measurement region. A natural next step is to use the same stored ROI to generate consistent cropped images for downstream computer vision tasks.

The crop should remain a derived product, not a replacement for the original image. The full RAW would remain the source of truth, while the saved normalized ROI would make it possible to reproduce the same crop across all images even when JPEG and RAW dimensions differ.

This is the most immediately feasible extension because the required geometry is already part of the experiment record. It would also provide a clean input image for later object detection and segmentation, reducing the amount of irrelevant background presented to those methods.

### 16.4 Object bounding-box detection

A second extension is automatic identification of the objects being studied inside the acquisition area. In food experiments, for example, the image may contain several apple slices, fruit pieces, seeds, leaves, or other individual samples that should be followed separately.

The first goal would be to identify each object with a bounding box:

```text
full image
    -> experiment ROI
        -> object 1 bounding box
        -> object 2 bounding box
        -> object 3 bounding box
```

A bounding box does not describe the exact contour of an object. It simply records the rectangular region that contains it. This is often sufficient for counting objects, extracting individual image regions, assigning persistent object identities, or preparing data for a later segmentation model.

The controlled nature of Lumix G7 Vision makes this particularly attractive. Camera position, zoom, focus, illumination, exposure, and ROI are deliberately standardized. In many food-imaging experiments this may allow relatively simple image-processing methods to identify objects reliably before a trained neural network is considered.

Any detected object coordinates should be stored together with the method and parameters used to obtain them. As with the main ROI, derived bounding boxes should be reproducible from the original acquisition rather than existing only in exported cropped images.

### 16.5 Experiment-wide color calibration

A planned extension is an operator-triggered color-calibration workflow based on a Pantone/X-Rite reference target.

The intended idea is:

1. acquire the color reference under the same geometry and illumination used for the experiment;
2. derive and store an experiment-specific color profile or correction model;
3. keep the original RAW files unchanged;
4. apply the accepted profile consistently to images derived from every acquisition in that experiment.

This would connect the reference capture already present in the workflow with a reproducible color-correction step. The profile itself, the method used to derive it, and the identity of the reference image should become part of the experiment record so that calibrated images can be regenerated later rather than existing only as processed files.

Color calibration is more demanding than ROI cropping because the transformation must be scientifically validated. A correction that produces visually pleasing colors is not automatically suitable for quantitative analysis. The relationship between camera responses, the reference target, image development, and the final color space therefore needs to be made explicit and reproducible.

### 16.6 Semantic segmentation

Bounding boxes describe where an object is, but they do not identify its exact shape. Semantic segmentation would extend the analysis by assigning a class to individual pixels.

For a food-imaging application, a segmentation map might distinguish, for example:

```text
background
apple tissue
peel
cut surface
bruised or discolored region
other material
```

This could be implemented with convolutional neural networks (CNNs) or with other suitable segmentation methods. The choice should depend on the scientific question and on the available data rather than on a requirement to use deep learning.

CNN-based semantic segmentation is placed later in the feasibility roadmap because it usually requires a curated set of representative images and reliable pixel-level annotations. Training data must cover the biological and visual variability expected in real experiments, and model performance must be evaluated independently before segmented areas are treated as measurements.

The standardized acquisition produced by Lumix G7 Vision is an important advantage here. A segmentation model receives images with stable geometry, exposure, white balance, and timing rather than having to learn to compensate for avoidable acquisition variability. ROI cropping and object detection could also become preparatory stages for segmentation.

### 16.7 Agentic camera control - possible Lumix G7 Vision AI

A more exploratory direction is an agentic control layer built on top of the deterministic camera API and the four existing tools. This could remain a parallel project or eventually become a distinct extension such as **Lumix G7 Vision AI**.

The aim would not be to replace the reproducible workflow with unconstrained automation. An agent could instead assist with tasks such as:

- reading the current experiment state;
- explaining camera or analysis diagnostics;
- proposing the next safe operation;
- helping the operator interpret optimization results;
- coordinating camera actions within explicitly defined experimental limits;
- checking that required experiment files and acquisition conditions are present before proceeding.

Any agentic layer should preserve the safety rules already established by Lumix G7 Vision. In particular, it should never blindly repeat an uncertain physical capture, invent provenance, silently change a frozen time-series plan, or alter ISO and aperture without explicit operator intent.

This direction has a different character from ROI cropping, calibration, detection, or segmentation. Those features transform or analyze image data. Agentic control would instead add a reasoning layer around the physical experiment itself. For that reason, it may be better developed as a parallel project until its safety boundaries and scientific role are sufficiently clear.

## 17. License

Lumix G7 Vision is released under the **Apache License 2.0**. See [LICENSE](LICENSE).
