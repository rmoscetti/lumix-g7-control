"""
Lumix G7 Vision — Definitive acquisition tool

Provides the operator-facing acquisition workflow for a prepared experiment:
reference capture, frozen time-series planning, single-slot acquisition,
conservative recovery, resume, and read-only status reporting.

The central invariant is that series identity comes only from the materialized
``series_plan`` and explicit ``series_index`` provenance. Completed or uncertain
physical captures are never repeated automatically; recovery may retry transfer
or reconcile durable provenance, but it never invents ownership, re-plans the
timeline, or substitutes heuristic associations.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from lumix_g7.acquisition import (
    capture_and_stage_download,
    current_settings,
    finalize_download_with_sidecar,
)
from lumix_g7.analysis.raw import load_raw_frame
from lumix_g7 import LumixCamera
from lumix_g7.experiment import (
    plan_series,
    read_manifest,
    rebuild_manifest_index,
    register_frame,
    register_reference,
    series_slot_status,
    validate_experiment,
)
from lumix_g7.measurement import verify_acquisition
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import CAPTURE_JOURNAL_FILENAME
from lumix_g7.recovery import (
    reconcile_journal_and_pending,
    recover_capture_journal,
    recover_pending,
)


def _now() -> datetime:
    return datetime.now().astimezone()


def next_future_series_slot(
    root: Path,
    *,
    now: datetime | None = None,
) -> dict | None:
    """Return the earliest FUTURE slot from the authoritative status snapshot.
    
    Any ``UNRESOLVED`` slot blocks new acquisition until recovery is completed.
    ``COMPLETE`` and ``MISSED`` slots are skipped, and no new slot is synthesized
    when the frozen plan has no remaining future entry. The function is read-only;
    all status derivation remains owned by ``series_slot_status()``.
    """
    statuses = series_slot_status(root, now=now)
    unresolved = [
        entry["series_index"]
        for entry in statuses
        if entry["status"] == "UNRESOLVED"
    ]
    if unresolved:
        raise RuntimeError(
            "unresolved series provenance at slot(s) "
            f"{', '.join(str(index) for index in unresolved)}; "
            "recover before acquisition"
        )
    for entry in statuses:
        if entry["status"] == "FUTURE":
            return entry
    return None


def wait_until_planned_time(
    planned_time: datetime,
    *,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Wait for one timezone-aware absolute ``planned_time``.
    
    The remaining delay is recomputed against the same wall-clock deadline after
    every wake-up. This preserves the frozen experiment timeline and avoids
    accumulated interval drift. The function performs no scheduling, recovery, or
    camera work beyond waiting for the selected absolute time.
    """
    if not isinstance(planned_time, datetime):
        raise ValueError("planned_time must be a datetime")
    if planned_time.tzinfo is None:
        raise ValueError("planned_time must be timezone-aware")
    if clock is None:
        clock = _now
    if sleep is None:
        sleep = time.sleep
    while True:
        current = clock()
        if not isinstance(current, datetime):
            raise ValueError("clock must return a datetime")
        if current.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        remaining = (planned_time - current).total_seconds()
        if remaining <= 0:
            return
        sleep(remaining)


def acquire_series_slot(
    camera,
    *,
    root: Path,
    series_index: int,
    host_clock: Callable[[], datetime] | None = None,
    settle_seconds: float | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
) -> Path:
    """Capture and finalize one explicitly selected series slot.
    
    The supplied ``series_index`` is the sole slot identity. Before capture, the
    function validates the materialized plan, series-directory containment, camera
    RAW+JPEG mode, and agreement between camera readback and manifest acquisition
    settings. The final ROI is derived from the downloaded RAW geometry.
    
    A physical capture is issued at most once. If capture outcome is uncertain, the
    journal remains authoritative; if transfer fails, pending provenance remains
    authoritative. Registration occurs only after RAW and final sidecar are complete,
    so a manifest-index failure never causes recapture.
    """
    manifest = read_manifest(root)
    series_plan = manifest.get("series_plan")
    if series_plan is None:
        raise RuntimeError("experiment has no materialized series_plan")
    requested_count = series_plan.get("requested_count")
    if requested_count is None:
        raise RuntimeError("series_plan has no requested_count")
    if series_plan.get("interval_seconds") is None:
        raise RuntimeError("series_plan has no interval_seconds")
    if series_plan.get("planned_start") is None:
        raise RuntimeError("series_plan has no planned_start")
    if not isinstance(series_index, int) or isinstance(series_index, bool):
        raise ValueError(
            f"series_index must be an int, got {series_index!r}"
        )
    if series_index < 0 or series_index >= requested_count:
        raise ValueError(
            f"series_index {series_index} out of range "
            f"[0, {requested_count})"
        )
    series_dir = Path(root) / "series"
    root_resolved = Path(root).resolve()
    if series_dir.is_symlink():
        raise RuntimeError(
            f"series directory must not be a symlink: {series_dir}"
        )
    if not series_dir.is_dir():
        raise RuntimeError(f"series directory does not exist: {series_dir}")
    if series_dir.resolve().parent != root_resolved:
        raise RuntimeError(
            f"series directory must resolve to a direct child of the "
            f"experiment root: {series_dir}"
        )

    acquisition = manifest["acquisition"]
    requested_iso = int(acquisition["iso"])
    requested_aperture = float(acquisition["aperture"])
    requested_shutter_seconds = float(acquisition["shutter_seconds"])

    settings = current_settings(camera)
    if not settings["includes_raw"] or not settings["includes_jpeg"]:
        raise RuntimeError(
            f"RAW+JPEG is not enabled on the camera: {settings['quality']!r}"
        )
    _, _, _, acquisition_match = verify_acquisition(
        settings["iso"],
        settings["shutter_seconds"],
        settings["aperture"],
        requested_iso,
        requested_shutter_seconds,
        requested_aperture,
    )
    if acquisition_match is not True:
        raise RuntimeError(
            "camera readback does not match manifest acquisition: "
            f"iso={settings['iso']!r} shutter_seconds="
            f"{settings['shutter_seconds']!r} aperture="
            f"{settings['aperture']!r}"
        )
    current_shutter_display = str(settings["shutter_display"])
    if settle_seconds is None:
        settle_seconds = float(settings["shutter_seconds"]) + 3.0

    setup = manifest.get("setup") or {}
    source_roi_data = setup.get("roi")
    if source_roi_data is None:
        source_roi = None
    else:
        source_roi = AnalysisRoi.from_dict(source_roi_data)

    with camera.media_mode():
        baseline = list(camera.get_media_list())
    if host_clock is None:
        host_timestamp = _now()
    else:
        host_timestamp = host_clock()
    if not isinstance(host_timestamp, datetime):
        raise ValueError("host_clock must return a datetime")
    if host_timestamp.tzinfo is None:
        raise ValueError("host_clock must return a timezone-aware datetime")

    _item, _resource, _filename, destination, _size, shutter_seconds, _new = (
        capture_and_stage_download(
            camera,
            output_dir=series_dir,
            baseline=baseline,
            host_timestamp=host_timestamp,
            requested_iso=requested_iso,
            requested_aperture=f"{requested_aperture:g}",
            requested_shutter=current_shutter_display,
            source_roi=source_roi,
            series_index=series_index,
            settle_seconds=settle_seconds,
            poll_interval=poll_interval,
            discovery_timeout=discovery_timeout,
            download_attempts=download_attempts,
        )
    )

    frame = load_raw_frame(destination)
    width = frame.metadata.visible_width
    height = frame.metadata.visible_height
    if source_roi is None:
        final_roi = AnalysisRoi(
            left=0,
            top=0,
            right=width,
            bottom=height,
            image_width=width,
            image_height=height,
        )
    else:
        final_roi = map_roi(source_roi, width, height)
    finalize_download_with_sidecar(
        frame,
        destination=destination,
        host_timestamp=host_timestamp,
        roi=final_roi,
        requested_iso=requested_iso,
        requested_aperture=f"{requested_aperture:g}",
        requested_shutter_seconds=shutter_seconds,
        series_index=series_index,
    )
    register_frame(root, destination)
    return destination


def run_series(
    camera,
    *,
    root: Path,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    settle_seconds: float | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
) -> None:
    """Continue normal acquisition over the existing frozen series plan.
    
    Each iteration selects the next authoritative FUTURE slot, waits for its absolute
    deadline, and acquires that already-selected ``series_index``. ``COMPLETE`` and
    ``MISSED`` slots are never recaptured, while any ``UNRESOLVED`` slot stops the
    session for recovery.
    
    The same injected clock is used for status selection, waiting, and capture time,
    preventing restart-relative scheduling or accumulated interval drift.
    """
    clock_fn = _now if clock is None else clock
    while True:
        slot = next_future_series_slot(root, now=clock_fn())
        if slot is None:
            return
        wait_until_planned_time(
            slot["planned_time"],
            clock=clock_fn,
            sleep=sleep,
        )
        acquire_series_slot(
            camera,
            root=root,
            series_index=slot["series_index"],
            host_clock=clock_fn,
            settle_seconds=settle_seconds,
            poll_interval=poll_interval,
            discovery_timeout=discovery_timeout,
            download_attempts=download_attempts,
        )


def recover_series_provenance(
    camera,
    *,
    root: Path,
    download_attempts: int = 3,
) -> tuple[str, Path, int] | None:
    """Recover at most one unambiguous transient state from ``root/series``.
    
    The series directory is validated for containment before transient files are
    inspected. Recovery is delegated to the existing journal, pending, or
    journal+pending reconciliation primitive only after ``series_slot_status()``
    accepts the experiment's explicit slot ownership.
    
    Ambiguous states are preserved and rejected. This function never captures,
    re-plans, repairs the manifest inventory, or continues the series.
    """
    root = Path(root)
    root_resolved = root.resolve()
    series_dir = root / "series"
    if series_dir.is_symlink() or not series_dir.is_dir():
        raise RuntimeError(
            f"series directory missing or a symlink: {series_dir}"
        )
    if series_dir.resolve().parent != root_resolved:
        raise RuntimeError(
            f"series directory escapes the experiment root: {series_dir}"
        )

    journal_path = series_dir / CAPTURE_JOURNAL_FILENAME
    journal_exists = journal_path.exists()
    pendings = sorted(series_dir.glob("*.pending.json"))
    if not journal_exists and not pendings:
        return None
    if len(pendings) > 1:
        raise RuntimeError(
            f"{len(pendings)} pending(s) in {series_dir} without a single "
            f"unambiguous owner: stop, preserve all, no heuristic selection"
        )

    series_slot_status(root, now=_now())

    if journal_exists:
        if pendings:
            return reconcile_journal_and_pending(
                camera,
                output_dir=series_dir,
                pending_path=pendings[0],
                download_attempts=download_attempts,
            )
        return recover_capture_journal(
            camera,
            output_dir=series_dir,
            download_attempts=download_attempts,
        )
    return recover_pending(
        camera,
        output_dir=series_dir,
        pending_path=pendings[0],
        download_attempts=download_attempts,
    )


def resume_series(
    camera,
    *,
    root: Path,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    settle_seconds: float | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
) -> None:
    """Resume an existing frozen experiment conservatively.
    
    Resume first attempts one provenance recovery, then rechecks authoritative slot
    state. Remaining ``UNRESOLVED`` slots stop the operation. Only after local truth
    is consistent is the redundant manifest index rebuilt, after which normal series
    acquisition continues on the original absolute timeline.
    
    No recovered or completed slot is recaptured, and no new schedule is created.
    """
    clock_fn = _now if clock is None else clock
    recover_series_provenance(
        camera,
        root=root,
        download_attempts=download_attempts,
    )
    statuses = series_slot_status(root, now=clock_fn())
    unresolved = [
        entry["series_index"]
        for entry in statuses
        if entry["status"] == "UNRESOLVED"
    ]
    if unresolved:
        raise RuntimeError(
            "unresolved series provenance at slot(s) "
            f"{', '.join(str(index) for index in unresolved)}; "
            "recover before acquisition"
        )
    rebuild_manifest_index(root)
    run_series(
        camera,
        root=root,
        clock=clock_fn,
        sleep=sleep,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        discovery_timeout=discovery_timeout,
        download_attempts=download_attempts,
    )


def series_status_summary(
    root: Path,
    *,
    now: datetime | None = None,
) -> dict:
    """Return a read-only summary of authoritative series-slot status.
    
    The function only aggregates the list returned by ``series_slot_status()`` into
    ``total`` and per-state counts. It does not reinterpret slot ownership, alter
    paths or timestamps, repair provenance, or touch the camera.
    """
    slots = series_slot_status(root, now=now)
    counts = {
        "COMPLETE": 0,
        "MISSED": 0,
        "UNRESOLVED": 0,
        "FUTURE": 0,
    }
    for slot in slots:
        counts[slot["status"]] += 1
    return {
        "total": len(slots),
        "counts": counts,
        "slots": slots,
    }


def preflight_start_experiment(
    root: Path,
) -> tuple[dict, Path | None]:
    """Validate that an optimizer-created experiment is safe for a fresh start.
    
    The experiment must still be unplanned, its inventory empty, and its
    ``reference/`` and ``series/`` directories real direct children of the root.
    An existing registered reference may be reused only when its RAW and sidecar
    remain the exact expected reference artifacts.
    """
    root = Path(root)
    if root.is_symlink():
        raise RuntimeError(f"refusing symlinked root: {root}")
    manifest = read_manifest(root)
    plan = manifest.get("series_plan") or {}
    if not (
        plan.get("interval_seconds") is None
        and plan.get("requested_count") is None
        and plan.get("planned_start") is None
    ):
        raise RuntimeError("series_plan already materialized; fresh start requires UNPLANNED")
    if manifest.get("inventory") != []:
        raise RuntimeError("inventory must be empty for fresh start")
    # Both persistent subdirectories must stay inside the experiment root.
    root_resolved = Path(root).resolve()
    for sub in ("reference", "series"):
        sub_path = Path(root) / sub
        if sub_path.is_symlink():
            raise RuntimeError(f"refusing symlinked {sub}/: {sub_path}")
        if not sub_path.is_dir():
            raise RuntimeError(f"{sub}/ missing or not a directory: {sub_path}")
        if sub_path.resolve().parent != root_resolved:
            raise RuntimeError(f"{sub}/ must resolve to direct child of root: {sub_path}")
    series_dir = Path(root) / "series"
    if any(series_dir.iterdir()):
        raise RuntimeError("series/ must be empty for fresh start")
    # Reuse is allowed only for an already registered, structurally valid reference.
    reference = manifest.get("reference")
    reference_dir = Path(root) / "reference"
    if reference is None:
        if any(reference_dir.iterdir()):
            raise RuntimeError("reference/ contains artifact but manifest reference is None; resolve/recover/rebuild required")
        return manifest, None
    # Revalidate the registered reference through the canonical experiment API.
    reference_path = Path(root) / reference
    # Registration is idempotent when the same authoritative pair is already present.
    register_reference(root, reference_path)
    # No unrelated or transient artifact may share the definitive reference directory.
    names = sorted(p.name for p in reference_dir.iterdir())
    expected = sorted([Path(reference).name, Path(reference).with_suffix(".json").name])
    if names != expected:
        raise RuntimeError(f"reference/ must contain exactly {expected}, found {names}")
    # Transient provenance is incompatible with a completed reusable reference.
    for p in reference_dir.iterdir():
        if p.suffix == ".pending.json" or p.name == CAPTURE_JOURNAL_FILENAME:
            raise RuntimeError(f"unexpected transient in reference/: {p.name}")
        if p.name not in expected:
            raise RuntimeError(f"unexpected artifact in reference/: {p.name}")
    if reference_path.is_symlink() or not reference_path.is_file():
        raise RuntimeError(f"registered reference missing or symlink: {reference_path}")
    sidecar = reference_path.with_suffix(".json")
    if sidecar.is_symlink() or not sidecar.is_file():
        raise RuntimeError(f"reference sidecar missing or symlink: {sidecar}")
    return manifest, reference_path


def verify_camera_experiment_settings(
    camera,
    manifest: dict,
) -> dict:
    """Verify camera readback against manifest acquisition and setup settings.
    
    RAW+JPEG capability, ISO, aperture, shutter, and—when configured—Kelvin white
    balance must match the experiment before acquisition proceeds. The check is
    read-only and never changes camera settings.
    """
    settings = current_settings(camera)
    if not settings.get("includes_raw") or not settings.get("includes_jpeg"):
        raise RuntimeError(f"RAW+JPEG not enabled: {settings.get('quality')!r}")
    acquisition = manifest.get("acquisition") or {}
    req_iso = acquisition.get("iso")
    req_ap = acquisition.get("aperture")
    req_sh = acquisition.get("shutter_seconds")
    _, _, _, ok = verify_acquisition(
        settings.get("iso"),
        settings.get("shutter_seconds"),
        settings.get("aperture"),
        req_iso,
        req_sh,
        req_ap,
    )
    if ok is not True:
        raise RuntimeError(
            f"camera acquisition mismatch: iso={settings.get('iso')!r} shutter={settings.get('shutter_seconds')!r} aperture={settings.get('aperture')!r} vs manifest {acquisition!r}"
        )
    expected_kelvin = (manifest.get("setup") or {}).get("white_balance_kelvin")
    if expected_kelvin is not None:
        mode = camera.get_setting("whitebalance")
        if getattr(mode, "raw_value", None) != "color_temp":
            raise RuntimeError(f"WB mode not color_temp: {getattr(mode, 'raw_value', None)!r}")
        menu = camera.get_current_menu()
        item = menu.find("menu_item_id_whitebalance_color_temp")
        if item is None:
            raise RuntimeError("WB menu item missing")
        raw_kelvin = item.attributes.get("option2")
        if raw_kelvin is None:
            raise RuntimeError("WB option2 missing")
        try:
            parsed = int(str(raw_kelvin).strip())
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"WB option2 malformed: {raw_kelvin!r}") from exc
        if parsed != expected_kelvin:
            raise RuntimeError(f"WB kelvin {parsed!r} != expected {expected_kelvin!r}")
    return settings


def acquire_reference(
    camera,
    *,
    root: Path,
    host_clock: Callable[[], datetime] | None = None,
    settle_seconds: float | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
) -> Path:
    """Capture and register one definitive reference RAW for the experiment.
    
    The reference uses the same acquisition settings and ROI-mapping rules as the
    series. An already registered reference is never recaptured automatically, and
    registration happens only after RAW download and final sidecar creation succeed.
    """
    manifest, existing = preflight_start_experiment(root)
    if existing is not None:
        raise RuntimeError("reference already registered; refusing to recapture")
    settings = verify_camera_experiment_settings(camera, manifest)

    reference_dir = Path(root) / "reference"
    acquisition = manifest["acquisition"]
    req_iso = int(acquisition["iso"])
    req_aperture = float(acquisition["aperture"])
    req_shutter_seconds = float(acquisition["shutter_seconds"])

    current_shutter_display = str(settings["shutter_display"])
    if settle_seconds is None:
        settle_seconds = float(settings["shutter_seconds"]) + 3.0

    setup = manifest.get("setup") or {}
    roi_data = setup.get("roi")
    if roi_data is None:
        source_roi = None
    else:
        source_roi = AnalysisRoi.from_dict(roi_data)

    with camera.media_mode():
        baseline = list(camera.get_media_list())
    if host_clock is None:
        host_timestamp = _now()
    else:
        host_timestamp = host_clock()
    if not isinstance(host_timestamp, datetime):
        raise ValueError("host_clock must return a datetime")
    if host_timestamp.tzinfo is None:
        raise ValueError("host_clock must return a timezone-aware datetime")

    _item, _resource, _filename, destination, _size, shutter_seconds, _new = capture_and_stage_download(
        camera,
        output_dir=reference_dir,
        baseline=baseline,
        host_timestamp=host_timestamp,
        requested_iso=req_iso,
        requested_aperture=f"{req_aperture:g}",
        requested_shutter=current_shutter_display,
        source_roi=source_roi,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        discovery_timeout=discovery_timeout,
        download_attempts=download_attempts,
    )

    frame = load_raw_frame(destination)
    w = frame.metadata.visible_width
    h = frame.metadata.visible_height
    if source_roi is None:
        final_roi = AnalysisRoi(left=0, top=0, right=w, bottom=h, image_width=w, image_height=h)
    else:
        final_roi = map_roi(source_roi, w, h)

    finalize_download_with_sidecar(
        frame,
        destination=destination,
        host_timestamp=host_timestamp,
        roi=final_roi,
        requested_iso=req_iso,
        requested_aperture=f"{req_aperture:g}",
        requested_shutter_seconds=shutter_seconds,
    )
    register_reference(root, destination)
    return destination


def _confirm_yes_no(question, *, input_fn=input, output_fn=print) -> bool:
    """Return the operator's explicit yes/no choice, defaulting to no."""
    while True:
        answer = input_fn(question).strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("", "n", "no"):
            return False
        output_fn("Please answer y or n.")


def run_start(
    camera,
    *,
    root: Path,
    acquisition_minutes: float,
    step_minutes: float,
    start_delay_minutes: float = 0.0,
    prompt=input,
    display=print,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    settle_seconds: float | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
) -> dict:
    """Run the operator-guided fresh-start workflow.
    
    The workflow reuses or captures the definitive reference, validates the
    experiment, waits for operator confirmation that samples are in place, verifies
    camera settings, materializes the absolute series plan, acquires slot zero, and
    continues the remaining frozen schedule.
    
    Reference and sample changes remain explicit operator actions; exposure, focus,
    zoom, and white balance are not changed by this orchestration.
    """
    manifest, existing_reference = preflight_start_experiment(root)
    display(f"experiment {manifest['experiment_id']}")
    display(f"setup focal {manifest['setup'].get('focal_length_mm')} WB {manifest['setup'].get('white_balance_kelvin')} ROI {manifest['setup'].get('roi')}")
    display(f"acquisition ISO {manifest['acquisition']['iso']} aperture {manifest['acquisition']['aperture']} shutter {manifest['acquisition']['shutter_seconds']}")
    display("keep focus on MF, do not move zoom, do not refocus, do not change exposure/WB")

    if existing_reference is None:
        display("place X-Rite/reference target in final sample plane, illumination ON, keep framing/zoom/focus unchanged")
        try:
            reference_confirmed = _confirm_yes_no(
                "Is the reference target ready for capture? [y/N]: ",
                input_fn=prompt,
                output_fn=display,
            )
        except EOFError as exc:
            raise RuntimeError("reference acquisition aborted by operator") from exc
        if not reference_confirmed:
            raise RuntimeError("reference acquisition aborted by operator")
        ref_path = acquire_reference(
            camera,
            root=root,
            host_clock=clock,
            settle_seconds=settle_seconds,
            poll_interval=poll_interval,
            discovery_timeout=discovery_timeout,
            download_attempts=download_attempts,
        )
        display(f"reference captured {ref_path}")
    else:
        display(f"reference already registered; reusing {existing_reference}")

    # Validate the definitive reference and experiment structure before samples replace it.
    validate_experiment(root)

    display("reference complete: remove X-Rite, place experimental samples, do not move camera/zoom, keep MF, do not refocus, do not change exposure/WB")
    try:
        samples_confirmed = _confirm_yes_no(
            "Are the experimental samples ready? [y/N]: ",
            input_fn=prompt,
            output_fn=display,
        )
    except EOFError as exc:
        raise RuntimeError("series start aborted by operator") from exc
    if not samples_confirmed:
        raise RuntimeError("series start aborted by operator")

    manifest = read_manifest(root)
    verify_camera_experiment_settings(camera, manifest)

    planned_manifest = plan_series(
        root,
        acquisition_minutes=acquisition_minutes,
        step_minutes=step_minutes,
        start_delay_minutes=start_delay_minutes,
    )

    # Slot zero is reserved from the newly materialized absolute plan before waiting.
    planned_start = datetime.fromisoformat(planned_manifest["series_plan"]["planned_start"])
    clock_fn = _now if clock is None else clock

    wait_until_planned_time(planned_start, clock=clock_fn, sleep=sleep)

    acquire_series_slot(
        camera,
        root=root,
        series_index=0,
        host_clock=clock_fn,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        discovery_timeout=discovery_timeout,
        download_attempts=download_attempts,
    )

    run_series(
        camera,
        root=root,
        clock=clock_fn,
        sleep=sleep,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        discovery_timeout=discovery_timeout,
        download_attempts=download_attempts,
    )

    final_manifest = read_manifest(root)
    display(f"start complete {final_manifest['experiment_id']}")
    return final_manifest


def _status_lines(summary: dict) -> list[str]:
    """Format an authoritative status summary for terminal display only."""
    counts = summary["counts"]
    lines = [
        "total={total} complete={complete} missed={missed} unresolved={unresolved} future={future}".format(
            total=summary["total"],
            complete=counts["COMPLETE"],
            missed=counts["MISSED"],
            unresolved=counts["UNRESOLVED"],
            future=counts["FUTURE"],
        )
    ]
    for slot in summary["slots"]:
        raw_path = slot["raw_path"] if slot["raw_path"] is not None else "-"
        lines.append(
            f"{slot['series_index']}  {slot['planned_time'].isoformat()}  "
            f"{slot['status']}  {raw_path}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    """Dispatch ``start``, ``resume``, and read-only ``status`` commands."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start")
    start.add_argument("experiment_root", type=Path)
    start.add_argument("--host", default="192.168.54.1")
    start.add_argument("--acquisition-minutes", required=True, type=float)
    start.add_argument("--step-minutes", required=True, type=float)
    start.add_argument("--start-delay-minutes", default=0.0, type=float)

    resume = subparsers.add_parser("resume")
    resume.add_argument("experiment_root", type=Path)
    resume.add_argument("--host", default="192.168.54.1")

    status = subparsers.add_parser("status")
    status.add_argument("experiment_root", type=Path)

    args = parser.parse_args(argv)
    if args.command == "start":
        with LumixCamera(args.host) as camera:
            run_start(
                camera,
                root=args.experiment_root,
                acquisition_minutes=args.acquisition_minutes,
                step_minutes=args.step_minutes,
                start_delay_minutes=args.start_delay_minutes,
            )
    elif args.command == "resume":
        with LumixCamera(args.host) as camera:
            resume_series(camera, root=args.experiment_root)
    else:
        summary = series_status_summary(args.experiment_root)
        for line in _status_lines(summary):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
