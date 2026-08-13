"""Single visible confirmation shot: 1/60s, f/5, ISO 800, indoor.

One capture only, no retry, no settings changes except shutter (restored
afterwards). Downloads the produced JPEG when it becomes available and
reports visibility statistics.
"""

from __future__ import annotations

import io
import logging
import time

import requests

from lumix_g7 import LumixCamera, LumixCaptureUncertainError

HOST = "192.168.54.1"
BINARY_BASE = f"http://{HOST}:50001"
TEST_SHUTTER = "60"  # display "60" == 1/60s, raw 1536/256
EXPECTED_CANDIDATES = ["DO1000200.JPG", "DO1000201.JPG", "DO1000202.JPG"]
OUTPUT = "DO1000200.JPG"
DOWNLOAD_TRIES = 9
DOWNLOAD_SPACING_SECONDS = 10
LOGGER = logging.getLogger("confirm_capture")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def _jpeg_stats(data: bytes) -> dict[str, object]:
    from PIL import Image

    stats: dict[str, object] = {"magic": data[:2], "bytes": len(data)}
    with Image.open(io.BytesIO(data)) as img:
        gray = img.convert("L")
        hist = gray.histogram()
        stats["size"] = img.size
        stats["mean_luma"] = round(
            sum(count * i for i, count in enumerate(hist))
            / (img.size[0] * img.size[1]),
            1,
        )
    return stats


def _download_newest_jpeg(camera: LumixCamera) -> tuple[str | None, bytes | None]:
    camera._transport.request(
        "camcmd", operation="playmode", params={"value": "playmode"}
    )
    time.sleep(1.5)
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        for name in EXPECTED_CANDIDATES:
            with requests.get(
                f"{BINARY_BASE}/{name}", stream=True, timeout=30
            ) as resp:
                if resp.status_code == 200:
                    return name, resp.content
        LOGGER.info(
            "file_not_available attempt=%d/%d (next try in %ds)",
            attempt,
            DOWNLOAD_TRIES,
            DOWNLOAD_SPACING_SECONDS,
        )
        time.sleep(DOWNLOAD_SPACING_SECONDS)
    return None, None


def main() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    initial_raw: str | None = None
    initial_display: str | None = None
    try:
        camera.connect()
        initial = camera.get_shutter_speed()
        initial_raw = initial.raw_value
        initial_display = initial.display_value
        print(f"SHUTTER_INITIAL raw={initial_raw!r} display={initial_display!r}")

        set_result = camera.set_shutter_speed(TEST_SHUTTER)
        print(
            "SHUTTER_SET",
            {
                "requested": TEST_SHUTTER,
                "result": set_result.result,
                "raw_written": "1536/256",
            },
        )
        time.sleep(0.5)
        applied = camera.get_shutter_speed()
        print(
            "SHUTTER_APPLIED",
            {
                "raw": applied.raw_value,
                "display": applied.display_value,
                "seconds": applied.seconds,
            },
        )
        if applied.display_value != TEST_SHUTTER:
            print("SHUTTER_APPLY_MISMATCH — aborting without capture")
            return

        input(">>> Controlla la barretta esposimetrica sul display e premi INVIO per scattare: ")
        started = time.monotonic()
        result = camera.capture()
        elapsed = time.monotonic() - started
        print(
            "CAPTURE_OK",
            {
                "operation": result.operation,
                "result": result.result,
                "duration_seconds": round(elapsed, 3),
            },
        )
    except LumixCaptureUncertainError as exc:
        print("CAPTURE_UNCERTAIN", exc)
        print("Outcome on the camera unknown; no retry performed.")
        return
    finally:
        try:
            camera.close()
        except Exception:  # noqa: BLE001
            pass

    downloader = LumixCamera(HOST, read_retries=0)
    try:
        downloader.connect()
        name, data = _download_newest_jpeg(downloader)
        if name is None:
            print("FILE_NOT_AVAILABLE still missing after retries")
            return
        with open(OUTPUT, "wb") as handle:
            handle.write(data)
        print("FILE_DOWNLOADED", {"name": name, **{k: v for k, v in _jpeg_stats(data).items()}})
    finally:
        try:
            downloader.close()
        except Exception:  # noqa: BLE001
            pass

    restorer = LumixCamera(HOST, read_retries=0)
    try:
        restorer.connect()
        restore_result = restorer.set_shutter_speed(initial_raw or initial_display or "1300")
        print("SHUTTER_RESTORE", {"result": restore_result.result})
        time.sleep(0.5)
        restored = restorer.get_shutter_speed()
        print(
            "SHUTTER_RESTORED",
            {
                "raw": restored.raw_value,
                "display": restored.display_value,
                "matches_initial": restored.raw_value == initial_raw
                and restored.display_value == initial_display,
            },
        )
    finally:
        try:
            restorer.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
