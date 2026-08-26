

# Lumix G7 Vision

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="images/logo.png">
    <img src="images/logo.png" alt="Lumix G7 Vision logo" width="620">
  </picture>
</p>

Lumix G7 Vision is a Python toolkit designed to use a Panasonic Lumix DMC-G7 for controlled computer vision experiments.

In scientific imaging, image acquisition is the first step of the measurement process. If you are analyzing color, texture, or shape over time, you cannot afford silent changes in zoom, focus, white balance, or exposure between shots.

This project provides a reproducible workflow to fix the photographic setup, optimize exposure based on real RAW data, capture time-series images on an absolute timeline, and analyze the results.

*(Note. Tested on a **Panasonic Lumix DMC-G7 running firmware D2.80**. This project is not affiliated with Panasonic).*

## 1. Why this project exists

Standard camera remote-control libraries usually just send commands. Lumix G7 Vision goes further by treating camera settings as part of the experimental method.

It controls, records, or relies on a fixed experimental configuration including:

- Camera position, framing, focal length, and focus
- White balance
- A specific Region of Interest (ROI)
- Operator-chosen ISO and aperture
- Shutter speed optimized from real RAW sensor data
- Strict acquisition timing
- The identity, history, and metadata of every RAW file

By combining controlled illumination, a fixed physical setup, and software-controlled acquisition, you reduce the risk that changes in the images are caused by unintended changes in the acquisition setup rather than by the sample itself.

## 2. The workflow

The core process is divided into four stages, each managed by a dedicated tool:

```text
SETUP  ->  OPTIMIZE  ->  ACQUIRE  ->  OFFLINE
```

| Tool                      | Purpose                                                                     |
| ------------------------- | --------------------------------------------------------------------------- |
| `tools/lumix_setup.py`    | Define framing, white balance, focal length, and ROI.                       |
| `tools/lumix_optimize.py` | Keep ISO/aperture manual, search for a suitable shutter speed using RAW data. |
| `tools/lumix_acquire.py`  | Capture a reference image and a time-series on a fixed timeline.            |
| `tools/lumix_offline.py`  | Validate data, analyze results, or recover incomplete transfers.            |

Data flows linearly. The output of one stage automatically becomes the input for the next, so you never have to re-enter parameters:

```text
setup.json -> manifest.json -> RAWs/sidecars -> analysis.csv
```

For a detailed walkthrough, see the [User Guide](docs/USER_GUIDE.md).

## 3. Core tools

### 3.1 Setup (`lumix_setup.py`)

Run this after physically preparing your camera, target, and lighting. It captures a setup JPEG, reads the focal length, sets and records the selected white balance, and lets you define the ROI.

**Output:** `setup/setup.json`, `setup/setup.jpg`, and `setup/setup_roi.jpg`.

### 3.2 Optimize (`lumix_optimize.py`)

ISO and aperture remain under your manual control because they affect noise and depth of field. The tool searches for a suitable shutter speed by taking real RAW photos and analyzing the sensor data inside the ROI.

**Output:** optimization RAW files plus `optimize/analysis.csv` and `optimize/metrics.csv`. When you accept a configuration, the tool creates `experiment/manifest.json`, combining the setup information with the selected acquisition settings.

### 3.3 Acquire (`lumix_acquire.py`)

Executes the experiment. It captures a reference image and starts the time-series. The timeline is absolute: if a 10-minute interval is missed, it is marked as `MISSED` rather than shifting the whole experiment forward.
**Output:** RAW files and individual JSON sidecars for every shot.

### 3.4 Offline (`lumix_offline.py`)

Post-acquisition tools to validate the dataset, build the final `analysis.csv` from the time-series, or recover incomplete Wi-Fi transfers without blindly repeating shots.

## 4. Data storage

The project separates metadata logically:

- **`setup.json`** contains the physical setup (focal length, WB, ROI).
- **`manifest.json`** contains the overall experiment plan (setup + exposure settings + timeline).
- **Sidecar `.json` files** accompany every RAW and contain its specific provenance, including timestamps, requested acquisition settings, focal length, ROI, and series identity where applicable.
- **CSV files** store detailed optimization analysis (`optimize/analysis.csv`), compact optimization and temporal-SNR metrics (`optimize/metrics.csv`), and the final time-series results (`experiment/analysis.csv`).

## 5. Installation

Requires **Python 3.11+**. The project uses `uv`.

To install the full environment from the source tree:

```sh
uv sync --locked --all-extras
```

*Note. In the current 0.2.x series, the four operational scripts live in the `tools/` folder. Installing the wheel gives you the core `lumix_g7` Python library.*

## 6. Hardware preparation

- Tested on the Panasonic Lumix DMC-G7 (firmware D2.80)
- Wi-Fi remote-control mode (default IP: `192.168.54.1`)
- Physical exposure dial set to Manual (M)

*Tip. The G7 Wi-Fi connection is time-sensitive. Prepare your terminal command first, activate the camera's Wi-Fi, connect your PC, and run the command immediately.*

## 7. Quick start

Assume a working directory: `my_study/`

**1. Setup**

```sh
uv run python tools/lumix_setup.py my_study/setup --host 192.168.54.1 --white-balance-kelvin 5000
```

**2. Optimize** (Example: locking ISO 800 and f/8)

```sh
uv run python tools/lumix_optimize.py my_study/setup my_study/optimize my_study/experiment --host 192.168.54.1 --iso 800 --aperture 8 --start-shutter 1 --max-shutter-seconds 4.0
```

**3. Acquire** (Example: 60 min total, 1 shot every 10 min)

```sh
uv run python tools/lumix_acquire.py start my_study/experiment --host 192.168.54.1 --acquisition-minutes 60 --step-minutes 10
```

**4. Validate & Analyze**

```sh
uv run python tools/lumix_offline.py validate my_study/experiment
uv run python tools/lumix_offline.py analyze my_study/experiment
```

## 8. Design choices & safeguards

To ensure scientific validity, the library enforces several strict rules:

- **ISO and aperture remain operator choices:** The operational workflow does not optimize them automatically.
- **Real settings only:** The optimizer only uses discrete shutter speeds the G7 actually supports.
- **Verification:** Requested settings are checked against the metadata recorded in the RAW file.
- **Strict timelines:** Missing a shot does not delay the next one. A missed slot stays missed.
- **No blind capture retries:** If a capture result is uncertain, the software does not automatically repeat the shutter command. Recovery procedures are used to determine whether the acquisition can be completed safely.

## 9. RAW metrics

The optimizer does not rely on processed JPEGs. It looks directly at the R, G1, G2, and B Bayer sensor sites inside your defined ROI to evaluate exposure percentiles, clipping, and sharpness. Full details are in the User Guide.

## 10. Library usage

While the `tools/` scripts handle the main workflow, the core `lumix_g7` package can be used for custom scripts:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    state = camera.get_state()
    print(state.camera_mode, state.battery)
```

## 11. Testing

The project includes more than **1,100 automated tests**, including tests that use real Panasonic G7 JPEG and RW2 fixtures. Hardware validation covers connection and state handling, capture and download, recovery, RAW decoding, optimization, time-series acquisition, and interruption/resume behavior.

## 12. Scope and limitations

**Currently supported:** Wi-Fi control, RAW+JPEG workflows, ROI, absolute time-series acquisition, exposure optimization via RAW analysis, and incomplete-transfer recovery.

**Out of scope for the current 0.2.x series:** Video workflows, live-view streaming, Bulb mode, automatic optimization of ISO or aperture, and other Panasonic models.

## 13. Documentation

- [User Guide](docs/USER_GUIDE.md) explains how to conduct an experiment with the four operational tools, including parameters, file flows, recovery procedures, and Panasonic G7 reference tables.
- [Expert Guide](docs/EXPERT_GUIDE.md) explains the package architecture, public Python API, Panasonic protocol behavior, provenance and recovery models, RAW analysis, testing strategy, and extension points.

## 14. History

Version 0.1.0 started as `lumix-g7-control`, a small experimental library for testing reliable Wi-Fi control of the G7.

Version 0.2.0 moved the project from simple remote control to a traceable experimental acquisition system for computer vision data. This transition also introduced the `lumix-g7-vision` name.

Version 0.2.1 replaces textual READY gates with conservative y/n confirmations, makes operator-abort handling consistent, and adds the complete User Guide, Expert Guide, and dedicated guide artwork. The scientific capture, timeline, recovery, and RAW-analysis models remain unchanged.

## 15. Roadmap

Future work, roughly ordered by implementation feasibility:

1. **ROI Cropping:** Generate consistent derived image crops using the already-saved normalized ROI.
2. **Object Detection:** Identify bounding boxes for items within the controlled framing, for example individual food samples.
3. **Color Calibration:** Derive experiment-wide correction models from an X-Rite/Pantone reference target and apply them reproducibly to derived images while preserving the original RAW files.
4. **Semantic Segmentation:** Add pixel-level classification of samples, including CNN-based approaches where appropriate.
5. **Agentic Control:** Explore an AI-assisted control layer for experiment state, diagnostics, and safe operation, potentially as a separate Lumix G7 Vision AI project.

## 16. License

Released under the **Apache License 2.0**. See [LICENSE](LICENSE).
