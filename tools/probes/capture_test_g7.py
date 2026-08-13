import logging
import time
from datetime import datetime, timezone

from lumix_g7 import LumixCamera, LumixCaptureUncertainError

HOST = "192.168.54.1"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def main() -> None:
    camera = LumixCamera(HOST, read_retries=0)
    try:
        camera.connect()
        print("STATE_INITIAL", camera.get_state())
        print("QUALITY_BEFORE", camera.get_setting("quality").raw_value)
        started = time.monotonic()
        result = camera.capture()
        elapsed = time.monotonic() - started
        print(
            "CAPTURE_OK",
            {
                "operation": result.operation,
                "result": result.result,
                "http_status": result.http_status,
                "duration_seconds": round(elapsed, 3),
                "sent_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
        )
    except LumixCaptureUncertainError as exc:
        print("CAPTURE_UNCERTAIN", exc)
        print(
            "The camera may or may not have taken the photo; "
            "no retry was performed."
        )
        raise SystemExit(2)
    finally:
        camera.close()
        print("SESSION_CLOSED")


if __name__ == "__main__":
    main()
