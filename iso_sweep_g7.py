"""Full ISO sweep for the DMC-G7.

Writes every ISO value the G7 allmenu declares, exactly once each,
re-reads after every write to confirm it was applied, then restores the
original value and verifies. No write retries; on a failed or ambiguous
write the current value is re-read and the outcome logged.
"""

from __future__ import annotations

import logging
import time

from lumix_g7 import ISO_AUTO_VALUES, ISO_SENSITIVITIES, IsoSetting, LumixCamera, LumixError

PROBE_LOG = "lumix_iso_sweep_probe.log"
LOGGER = logging.getLogger(__name__)


def _read_iso(camera: LumixCamera, stage: str) -> IsoSetting | None:
    try:
        setting = camera.get_iso()
    except LumixError as exc:
        LOGGER.warning(
            "iso_read stage=%s operation=%s result=%s raw=%r error=%s",
            stage,
            getattr(exc, "operation", None),
            getattr(exc, "result", None),
            getattr(exc, "raw_response", None),
            exc,
        )
        return None
    LOGGER.info("iso_read stage=%s raw=%s", stage, setting.raw_value)
    return setting


def probe_iso_sweep() -> None:
    values: list[int | str] = sorted(ISO_SENSITIVITIES) + sorted(ISO_AUTO_VALUES)
    camera = LumixCamera("192.168.54.1", read_retries=0)
    results: list[tuple[int | str, bool, str]] = []
    try:
        camera.connect()
        LOGGER.info("probe_connected access=%r", camera.access_info)

        initial = _read_iso(camera, "initial")
        if initial is None:
            raise RuntimeError("ISO sweep aborted: could not read initial ISO")
        LOGGER.info("iso_sweep_plan values=%r restore_to=%s", values, initial.raw_value)

        for value in values:
            label = str(value)
            try:
                result = camera.set_iso(value)
            except LumixError as exc:
                current = _read_iso(camera, f"write_failure_for_{label}")
                outcome = (
                    current.raw_value if current is not None else f"unreadable:{exc}"
                )
                LOGGER.error(
                    "iso_value value=%s write_failed operation=%s result=%s "
                    "current=%s error=%s",
                    label,
                    getattr(exc, "operation", None),
                    getattr(exc, "result", None),
                    outcome,
                    exc,
                )
                results.append((value, False, f"write_failed current={outcome}"))
                continue
            applied = _read_iso(camera, f"after_set_{label}")
            if applied is None:
                results.append((value, False, "read_back_failed"))
                continue
            ok = applied.raw_value == label
            LOGGER.info(
                "iso_value value=%s write=%s applied=%s ok=%s",
                label,
                result.result,
                applied.raw_value,
                ok,
            )
            results.append((value, ok, f"applied={applied.raw_value}"))
            time.sleep(0.5)

        restore = camera.set_iso(initial.raw_value)
        LOGGER.info("iso_restore result=%s raw=%r", restore.result, restore.raw_response)
        restored = _read_iso(camera, "after_restore")
        if restored is not None:
            LOGGER.info(
                "iso_restored raw=%s ok=%s",
                restored.raw_value,
                restored.raw_value == initial.raw_value,
            )

        failed = [r for r in results if not r[1]]
        LOGGER.info(
            "iso_sweep_result total=%s ok=%s failed=%r initial=%s restored=%s",
            len(results),
            len(results) - len(failed),
            failed,
            initial.raw_value,
            restored.raw_value if restored is not None else "unreadable",
        )
    finally:
        camera.close()
        LOGGER.info("probe_closed state=%s", camera.connection_state.value)


if __name__ == "__main__":
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = logging.FileHandler(PROBE_LOG, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    probe_iso_sweep()
