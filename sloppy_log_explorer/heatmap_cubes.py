"""Sparse reception cubes built from the same retained rows as the 2D maps."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from functools import lru_cache, partial
from statistics import median
from typing import TypedDict

import numpy as np

from .models import LoadedLog
from .parser import _GPS_HELPER_ALT, _METRES_PER_FOOT, _coerce_numeric_series, _parse_coordinate_text


HEIGHT_SOURCES = ("gps", "altitude")
_HEIGHT_HEADERS = {
    "gps": re.compile(r"gps\s*alt(?:itude)?\s*\(\s*(m|ft)\s*\)", re.I),
    "altitude": re.compile(r"altitude\s*\(\s*(m)\s*\)", re.I),
}


class SourceCoverage(TypedDict):
    recordings: int
    readings: int


class HeightCoverage(TypedDict):
    eligibleRecordings: int
    eligibleReadings: int
    gps: SourceCoverage
    altitude: SourceCoverage


def empty_height_coverage() -> HeightCoverage:
    return {
        "eligibleRecordings": 0,
        "eligibleReadings": 0,
        "gps": {"recordings": 0, "readings": 0},
        "altitude": {"recordings": 0, "readings": 0},
    }


def _height_column(log: LoadedLog, source: str) -> tuple[str, float] | None:
    # Use one physical column per recording. Prefer the metre column when a
    # recording exposes both units of the same GPS sensor.
    pattern = _HEIGHT_HEADERS[source]
    alternate = None
    for column in log.dataframe.columns:
        match = pattern.fullmatch(str(column).strip())
        if match:
            if match[1].lower() == "m":
                return column, 1.0
            alternate = column, _METRES_PER_FOOT
    if alternate is not None:
        return alternate
    gps = log.gps_columns
    if source == "gps" and gps is not None and gps.altitude == _GPS_HELPER_ALT:
        label = gps.altitude_label or ""
        feet = re.search(r"\(\s*(?:ft|feet)\s*\)", label, re.I)
        return gps.altitude, _METRES_PER_FOOT if feet else 1.0
    return None


def bin_reception_cubes(
    log: LoadedLog,
    fixes: Sequence[tuple[int, float, float]],
    values: np.ndarray,
    origin: tuple[float, float],
    cell_size: float,
    height_source: str,
    check_cancelled: Callable[[], None],
) -> tuple[list[list[int | float]], HeightCoverage]:
    """Return one [east, north, height, median, count] row per occupied cube."""
    from .reception import reception_cell_key

    coverage = empty_height_coverage()
    eligible = np.flatnonzero(np.isfinite(values))
    if not eligible.size:
        return [], coverage
    coverage.update(eligibleRecordings=1, eligibleReadings=int(eligible.size))
    rows = [fixes[index][0] for index in eligible]
    cube_values: dict[tuple[int, int, int], list[float]] = defaultdict(list)
    for source in HEIGHT_SOURCES:
        check_cancelled()
        resolved = _height_column(log, source)
        if resolved is None:
            continue
        column, to_metres = resolved
        heights = _coerce_numeric_series(log.dataframe[column].iloc[rows]).to_numpy(dtype=float, na_value=np.nan)
        valid = np.flatnonzero(np.isfinite(heights))
        coverage[source] = {"recordings": int(bool(valid.size)), "readings": int(valid.size)}
        if source != height_source:
            continue
        gps = log.gps_columns
        positions = None
        if column == _GPS_HELPER_ALT and gps is not None and gps.position_column is not None:
            # Reparse the chosen GPS field for its inline unit. The numeric
            # helper alone carries the raw reading used by other log views.
            positions = log.dataframe[gps.position_column].iloc[rows].to_numpy()
            parse_position = lru_cache(maxsize=256)(
                partial(_parse_coordinate_text, altitude_metres_per_unit=to_metres)
            )
        for visited, offset in enumerate(valid):
            if visited % 4096 == 0:
                check_cancelled()
            index = eligible[offset]
            _, latitude, longitude = fixes[index]
            x, y = reception_cell_key(latitude, longitude, origin, cell_size)
            height = heights[offset] * to_metres
            if positions is not None:
                parsed = parse_position(str(positions[offset]))
                if parsed is not None and parsed[2] is not None:
                    height = parsed[2]
            z = math.floor(max(0.0, height) / cell_size)
            cube_values[x, y, z].append(float(values[index]))
    check_cancelled()
    return [[*key, float(median(observations)), len(observations)] for key, observations in sorted(cube_values.items())], coverage
