"""One photo with sensible indoor settings, then download it.

Demo values (ISO 800, 1/60s, ~f/5, JPEG Fine, daylight WB, center
focus) are reasonable for a typical indoor scene but DO NOT guarantee a
correct exposure: ambient light varies, so adapt them to your real
metering.

The aperture is set to f/5 only if the mounted lens supports it at the
current focal length (checked via get_lens_info()); otherwise the
current aperture is left unchanged.

Download uses the camera's binary file server (port 50001) with gentle
polling and an explicit timeout. Note: the file appears asynchronously
after capture() returns and the Wi-Fi listing can lag, so a short wait
loop is normal. Never call capture() a second time because the file is
slow to appear.
"""

import time

import requests

from lumix_g7 import LumixCamera

CAMERA_HOST = "192.168.54.1"
BINARY_BASE = f"http://{CAMERA_HOST}:50001"
# LAST_KNOWN_NUMBER is the newest file number on the SD card BEFORE this
# run (e.g. 200 if the last photo on the card is DO1000200.JPG). The
# download helper only guesses new names upward from here: the Panasonic
# listing is unreliable, so this simple approach needs a manual starting
# point. UPDATE THIS VALUE to the newest number on your SD card before
# running. It is only a limitation of this example's download method:
# capture() itself works without it, and a download timeout does NOT mean
# the shot failed - never send a second capture() just because the file
# is slow to appear.
LAST_KNOWN_NUMBER = 200
DOWNLOAD_TRIES = 9       # 9 attempts * 10s spacing = max ~90s wait
DOWNLOAD_SPACING = 10.0


def download_newest_photo(camera: LumixCamera) -> str | None:
    """Download the newest JPG. Returns the local file name or None.

    The library has no download API yet, so this helper talks to the
    verified binary server directly. The camera must be switched to
    playmode for the file server to serve files (done by the caller).
    """
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        for number in range(LAST_KNOWN_NUMBER + 1, LAST_KNOWN_NUMBER + 6):
            name = f"DO{number:07d}.JPG"
            with requests.get(f"{BINARY_BASE}/{name}", stream=True, timeout=30) as resp:
                if resp.status_code == 200:
                    with open(name, "wb") as handle:
                        handle.write(resp.content)
                    print(f"downloaded {name} ({len(resp.content)} bytes)")
                    return name
        print(f"file not available yet, retrying ({attempt}/{DOWNLOAD_TRIES})...")
        time.sleep(DOWNLOAD_SPACING)
    print("no new file appeared within the timeout - the capture may still "
          "have succeeded, check the camera screen or try the download again later")
    return None


def main() -> None:
    with LumixCamera(CAMERA_HOST) as camera:
        state = camera.get_state()
        print(f"connected: cammode={state.camera_mode} battery={state.battery}")

        camera.set_iso(800)
        camera.set_shutter_speed("60")          # 1/60s
        lens = camera.get_lens_info()
        if lens.open_aperture and lens.closed_aperture:
            if lens.open_aperture <= 5.0 <= lens.closed_aperture:
                camera.set_aperture("5.0")
            else:
                print("f/5 not in the current lens range, aperture left unchanged")
        camera.set_picture_quality("fine")
        camera.set_white_balance("daylight")

        confirmed = camera.set_focus_position(500, 500)
        print(f"focus point: {confirmed.confirmed_x},{confirmed.confirmed_y}")
        camera.trigger_one_shot_autofocus()

        result = camera.capture()
        print(f"capture: {result.result} (took {result.duration_seconds:.3f}s)")
        if result.result != "ok":
            return

        camera._transport.request("camcmd", operation="playmode", params={"value": "playmode"})
        time.sleep(1.5)
        try:
            download_newest_photo(camera)
        finally:
            camera._transport.request("camcmd", operation="recmode", params={"value": "recmode"})


if __name__ == "__main__":
    main()
