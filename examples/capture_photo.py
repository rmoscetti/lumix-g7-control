"""Take one photo with sensible indoor settings.

Demo values: ISO 800, 1/60s, ~f/5, JPEG Fine, daylight WB, center
focus. They fit a typical indoor scene, but the exposure is not
guaranteed: ambient light varies, so adapt them to what your metering
says.

Two things the script does not check (the real tests did): an exposure
mode that accepts manual settings (we used the physical M dial), and
the focus selector on MF for ``set_focus_position()`` /
``trigger_one_shot_autofocus()``.

The aperture is set to f/5 only if the mounted lens allows it at the
current focal length (checked via get_lens_info()); otherwise it is
left unchanged.

``capture()`` returns before file availability has been confirmed. On
the tested G7, Wi-Fi content discovery/listing was observed to lag
significantly. File discovery and download are not part of the 0.1.0
API.
"""

from lumix_g7 import LumixCamera

CAMERA_HOST = "192.168.54.1"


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


if __name__ == "__main__":
    main()
