"""Temporary passive-idle probe for the DMC-G7 keepalive experiment.

Establishes a session (req_acc + 2s wait + recmode + single getstate),
closes it completely, and records the exact end time of the last
request. No further camera traffic of any kind.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from lumix_g7 import LumixCamera

PROBE_LOG = "lumix_idle_probe.log"
LOGGER = logging.getLogger(__name__)


def probe_idle_session() -> None:
    camera = LumixCamera(
        "192.168.54.1",
        read_retries=0,
        keepalive_interval=10.0,
        access_delay=2.0,
    )
    try:
        camera.connect()
        LOGGER.info(
            "session_established access=%r state_received_at=%s",
            camera.access_info,
            camera.cached_state.received_at.isoformat(timespec="milliseconds"),
        )
        last_request_at = camera.cached_state.received_at
    finally:
        camera.close()
        closed_at = datetime.now(timezone.utc)
        LOGGER.info(
            "session_closed state=%s keepalive_active=%s closed_at=%s "
            "last_request_at=%s",
            camera.connection_state.value,
            camera.keepalive_active,
            closed_at.isoformat(timespec="milliseconds"),
            last_request_at.isoformat(timespec="milliseconds"),
        )


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_idle_session()
