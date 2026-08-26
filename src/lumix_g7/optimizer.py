"""
Lumix G7 Vision — Exposure optimization

Provides the deterministic numerical primitives used to evaluate RAW exposure
and select a shutter speed. The module contains no camera, filesystem, network,
or RAW-decoding code: it operates only on measurements already supplied by the
caller.

Exposure classification and shutter search are deliberately separated. The
classification reports the measured state of an image, while the search uses
those measurements to approach the defined RAW exposure target without
inventing unmeasured values.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Sequence

BLACK_LIMITED = "BLACK_LIMITED"
SAFE = "SAFE"
NEAR_WHITE = "NEAR_WHITE"
OVER = "OVER"

FOUND = "FOUND"
NO_SAFE = "NO_SAFE"
TARGET = "TARGET"


@dataclass(frozen=True)
class SiteMetrics:
    """Exposure measurements for one Bayer site, normalized to RAW limits.

    Values are expressed relative to the black and white levels of the sensor.
    They are not artificially clipped to the 0..1 interval: negative
    black-subtracted values and values above the nominal white level remain
    visible because they carry diagnostic information.
    """

    label: str
    mean_signal: float
    p99_9: float
    p99_99: float
    clipped_fraction: float


def classify_exposure(sites: Sequence[SiteMetrics]) -> str:
    """Classify exposure from measured Bayer-site statistics.

    Classification follows a fixed precedence: ``BLACK_LIMITED``, ``OVER``,
    ``NEAR_WHITE``, then ``SAFE``. The clipped-pixel fraction is retained as a
    diagnostic metric but does not by itself determine the exposure class.
    """
    if not sites:
        raise ValueError("no sites to classify")
    if any(s.mean_signal <= 0 or s.p99_9 <= 0 for s in sites):
        return BLACK_LIMITED
    if any(s.p99_9 >= 1.0 for s in sites):
        return OVER
    if any(s.p99_99 >= 1.0 for s in sites):
        return NEAR_WHITE
    return SAFE


RAW_EXPOSURE_TARGET_EV = 0.5
"""RAW exposure headroom, in EV below the normalized white level.

The target green level is derived as ``2 ** (-RAW_EXPOSURE_TARGET_EV)``.
With the current value of 0.5 EV, ``RAW_EV == 0`` places the highest green
99.99th percentile half a stop below white. ``RAW_EV == +0.5`` therefore
corresponds to that percentile reaching the normalized white level.
"""


def raw_exposure_target_level() -> float:
    """Return the normalized green level corresponding to ``RAW_EV == 0``.

    The value is derived from ``RAW_EXPOSURE_TARGET_EV`` rather than stored as a
    rounded constant, keeping the mathematical definition and implementation
    tied to the same parameter.
    """
    return 2.0 ** (-RAW_EXPOSURE_TARGET_EV)


def raw_exposure_offset_ev(sites: Sequence[SiteMetrics]) -> float:
    """Measure RAW exposure offset in EV relative to the defined target.

    The offset uses the larger 99.99th percentile of the two green Bayer sites,
    which are both required. A value of zero is exactly on target; negative
    values are below target and positive values are above it.

    This numeric quantity does not replace exposure classification.
    ``classify_exposure()`` remains the authority for states such as
    ``BLACK_LIMITED`` or ``NEAR_WHITE``. Invalid or non-positive green data are
    rejected instead of being converted into an invented EV value.
    """
    by_label = {s.label: s for s in sites if s.label in ("G1", "G2")}
    if "G1" not in by_label or "G2" not in by_label:
        raise ValueError("raw exposure offset requires both G1 and G2 sites")
    level = max(by_label["G1"].p99_99, by_label["G2"].p99_99)
    if level <= 0:
        raise ValueError(
            f"raw exposure offset undefined for non-positive green level {level}"
        )
    return math.log2(level / raw_exposure_target_level())


@dataclass(frozen=True)
class ShutterEntry:
    """One supported shutter setting with display label and duration."""

    display: str
    seconds: float


def build_shutter_table(
    entries: Sequence[ShutterEntry],
    max_shutter_seconds: float | None = None,
) -> tuple[ShutterEntry, ...]:
    """Build an ordered table of usable shutter settings.

    Only positive exposure times are retained. An optional maximum duration is
    an exclusive search limit rather than a property of the global shutter
    table, allowing different workflows to impose different bounds.

    Duplicate durations keep the first display representation so one physical
    exposure time has one deterministic entry in the resulting table.
    """
    by_seconds: dict[float, ShutterEntry] = {}
    for entry in entries:
        seconds = entry.seconds
        if seconds <= 0:
            continue
        if max_shutter_seconds is not None and seconds >= max_shutter_seconds:
            continue
        by_seconds.setdefault(seconds, entry)
    return tuple(by_seconds[seconds] for seconds in sorted(by_seconds))


def nearest_shutter_index(table: Sequence[ShutterEntry], seconds: float) -> int:
    """Return the supported shutter nearest to a requested exposure time.

    When two entries are equally close, the shorter exposure is preferred. This
    tie rule makes quantization deterministic.
    """
    if not table:
        raise ValueError("shutter table must not be empty")
    best_index = 0
    best_delta = abs(table[0].seconds - seconds)
    for index, entry in enumerate(table):
        delta = abs(entry.seconds - seconds)
        if delta < best_delta:
            best_index = index
            best_delta = delta
    return best_index


def _capped_table(
    table: Sequence[ShutterEntry],
    max_shutter_seconds: float | None,
) -> tuple[ShutterEntry, ...]:
    """Return the portion of a shutter table allowed by the search cap."""
    if max_shutter_seconds is None:
        return tuple(table)
    capped = tuple(entry for entry in table if entry.seconds < max_shutter_seconds)
    if not capped:
        raise ValueError(f"no shutter below max_shutter_seconds={max_shutter_seconds}")
    return capped


def _capped_nearest_shutter(
    table: Sequence[ShutterEntry],
    seconds: float,
    max_shutter_seconds: float | None,
) -> str:
    """Quantize an exposure time to the nearest allowed shutter setting."""
    capped = _capped_table(table, max_shutter_seconds)
    return capped[nearest_shutter_index(capped, seconds)].display


def _start_shutter_for_iso(
    table: Sequence[ShutterEntry],
    measured_shutter_seconds: float,
    from_iso: int,
    to_iso: int,
    max_shutter_seconds: float | None,
) -> str:
    """Estimate a search starting shutter after an ISO change.

    The exposure-equivalent estimate is quantized to a supported shutter and is
    used only as a starting point for later measurement, never as a measured
    result.
    """
    seconds = measured_shutter_seconds * from_iso / to_iso
    return _capped_nearest_shutter(table, seconds, max_shutter_seconds)


def _start_shutter_for_aperture(
    table: Sequence[ShutterEntry],
    measured_shutter_seconds: float,
    from_aperture: float,
    to_aperture: float,
    max_shutter_seconds: float | None,
) -> str:
    """Estimate a search starting shutter after an aperture change.

    The exposure-equivalent estimate follows the square of the f-number ratio,
    then snaps to a supported shutter within the active search cap. It provides
    only an efficient starting point; the real RAW measurement remains
    authoritative.
    """
    seconds = measured_shutter_seconds * (to_aperture / from_aperture) ** 2
    return _capped_nearest_shutter(table, seconds, max_shutter_seconds)


@dataclass(frozen=True)
class TargetShutterSearchResult:
    """Describe the outcome of a measured shutter search.

    A selected shutter is always one that was actually evaluated and classified
    ``SAFE``. ``target_unbracketed`` records that the ideal ``RAW_EV == 0``
    crossing could not be enclosed by measured SAFE values, even though a best
    measured SAFE result was still available.

    ``evaluations`` preserves the exact shutter indices measured during the
    search, with each index appearing at most once.
    """

    selected_index: int | None
    selected_raw_ev: float | None
    termination: str
    target_unbracketed: bool
    evaluations: tuple[int, ...]


def find_target_shutter(
    evaluate: Callable[[int], tuple[str, float | None]],
    table: Sequence[ShutterEntry],
    start_index: int | None = None,
    max_shutter_seconds: float | None = 4.0,
) -> TargetShutterSearchResult:
    """Search for the measured SAFE shutter closest to ``RAW_EV == 0``.

    ``evaluate(index)`` is supplied by the caller and represents a real
    measurement at one shutter-table index. SAFE measurements must include a
    numeric RAW exposure offset; non-SAFE states may omit it because the search
    needs only their direction relative to the acceptable region.

    The search first seeks a bracket around the target and then narrows that
    bracket by index. Each shutter is measured at most once. If the target
    cannot be bracketed, the measured SAFE shutter with the smallest absolute
    RAW exposure offset is returned, preferring the shorter shutter on an exact
    tie. If no SAFE shutter is measured, the result is ``NO_SAFE``.

    ``max_shutter_seconds`` is an exclusive upper bound for this search only;
    ``None`` allows the complete supplied table.
    """
    if not table:
        raise ValueError("shutter table must not be empty")
    cap = len(table) - 1
    if max_shutter_seconds is not None:
        capped_cap = -1
        for index, entry in enumerate(table):
            if entry.seconds < max_shutter_seconds:
                capped_cap = index
        if capped_cap < 0:
            raise ValueError(
                f"no shutter below max_shutter_seconds={max_shutter_seconds}"
            )
        cap = capped_cap
    start = cap if start_index is None else start_index
    if not 0 <= start <= cap:
        raise ValueError(
            f"start_index {start} out of range 0..{cap} for the chosen cap"
        )

    measured: dict[int, tuple[str, float | None]] = {}
    evaluations: list[int] = []

    def probe(index: int) -> tuple[str, float | None]:
        if index in measured:
            return measured[index]
        evaluations.append(index)
        measured[index] = evaluate(index)
        return measured[index]

    def wants_longer(index: int) -> bool:
        state, raw_ev = measured[index]
        if state == BLACK_LIMITED:
            return True
        if state in (OVER, NEAR_WHITE):
            return False
        if raw_ev is None:
            raise ValueError("SAFE evaluation must provide a numeric RAW_EV")
        return raw_ev < 0.0

    def select() -> TargetShutterSearchResult:
        for index, (state, raw_ev) in measured.items():
            if state == SAFE:
                if raw_ev is None:
                    raise ValueError(
                        "SAFE evaluation must provide a numeric RAW_EV"
                    )
                if raw_ev == 0.0:
                    return TargetShutterSearchResult(
                        index, 0.0, TARGET, False, tuple(evaluations)
                    )
        safe = [
            (index, raw_ev)
            for index, (state, raw_ev) in measured.items()
            if state == SAFE
        ]
        if not safe:
            return TargetShutterSearchResult(
                None, None, NO_SAFE, False, tuple(evaluations)
            )
        selected = min(safe, key=lambda pair: (abs(pair[1]), pair[0]))
        unbracketed = not (
            any(raw_ev < 0.0 for _, raw_ev in safe)
            and any(raw_ev > 0.0 for _, raw_ev in safe)
        )
        return TargetShutterSearchResult(
            selected[0], selected[1], FOUND, unbracketed, tuple(evaluations)
        )

    state, raw_ev = probe(start)
    if wants_longer(start):
        lo = start
        index = start + 1
        step = 1
        while True:
            if index > cap:
                if lo == cap:
                    return select()
                index = lo + 1
                step = 1
                continue
            probe(index)
            if wants_longer(index):
                lo = index
                index += step
                step *= 2
            else:
                break
        hi = index
        while hi - lo > 1:
            mid = (lo + hi) // 2
            probe(mid)
            if wants_longer(mid):
                lo = mid
            else:
                hi = mid
        return select()
    last_non = start
    index = start - 1
    step = 1
    lo = None
    while index >= 0:
        probe(index)
        if wants_longer(index):
            lo = index
            break
        last_non = index
        index -= step
        step *= 2
    if lo is None:
        low = 0 if index < 0 else index + 1
        j = last_non - 1
        while j >= low:
            probe(j)
            if wants_longer(j):
                lo = j
                break
            j -= 1
    if lo is None:
        return select()
    hi = last_non
    while hi - lo > 1:
        mid = (lo + hi) // 2
        probe(mid)
        if wants_longer(mid):
            lo = mid
        else:
            hi = mid
    return select()


