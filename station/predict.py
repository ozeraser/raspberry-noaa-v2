"""Satellite pass prediction with the `predict` program, the same way the classic scripts do it.

What it does:
    Runs `predict -t <tle file> -p "<satellite>" <unix time>` which prints one line per minute
    of the next pass, for example:
        1764762182 Wed 03Dec25 11:43:02    0   12  117   57  281   2425  32458 *
    (unix time, day, date, time, elevation, azimuth, ...). The first line is the start of the
    pass, the last line the end, the highest elevation is the maximum - exactly how
    scripts/schedule_captures.sh reads it.

Inputs:
    A TLE file, a satellite name and a time window. predict itself also reads the station
    location from ~/.predict/predict.qth (written by the installer).

Example:
    for predicted in passes_between(Path("/home/pi/raspberry-noaa-v2/tmp/meteor-lrpt.tle"),
                                    "METEOR-M2 3", now, now + 86400):
        print(predicted.start_unix, predicted.max_elevation)
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

# Safety net: even at one pass every 90 minutes a week has about 110 passes.
MAX_PASSES_PER_SATELLITE = 400


@dataclass
class PredictedPass:
    start_unix: int
    end_unix: int
    max_elevation: int
    start_azimuth: int
    azimuth_at_max: int


class PredictError(Exception):
    """predict could not be run or printed something unexpected."""


def parse_predict_output(output: str) -> PredictedPass | None:
    """Read predict's per-minute lines; None when there is no usable pass."""
    rows = []
    for line in output.splitlines():
        columns = line.split()
        if len(columns) < 6 or not columns[0].isdigit():
            continue
        try:
            rows.append((int(columns[0]), int(float(columns[4])), int(float(columns[5]))))
        except ValueError:
            continue
    if not rows:
        return None

    start_unix, _, start_azimuth = rows[0]
    end_unix = rows[-1][0]
    max_elevation = 0
    azimuth_at_max = 0
    for _, elevation, azimuth in rows:
        # strictly higher, like the awk in schedule_captures.sh: the first highest minute wins
        if elevation > max_elevation:
            max_elevation = elevation
            azimuth_at_max = azimuth
    return PredictedPass(start_unix, end_unix, max_elevation, start_azimuth, azimuth_at_max)


def next_pass(tle_path: Path, satellite: str, from_unix: int,
              predict_command: str = "predict") -> PredictedPass | None:
    """The next pass of `satellite` at or after `from_unix` (or the one under way)."""
    command = [predict_command, "-t", tle_path.name, "-p", satellite, str(from_unix)]
    try:
        # cwd + short name: predict cannot cope with long TLE paths (see station/tle.py)
        completed = subprocess.run(command, cwd=str(tle_path.parent), capture_output=True,
                                   text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PredictError(f"could not run {predict_command}: {error}") from error
    predicted = parse_predict_output(completed.stdout)
    if predicted is None and completed.returncode != 0:
        # a broken predict must not look like "no more passes" (that would empty the plan)
        raise PredictError(f"{predict_command} failed with code {completed.returncode}: "
                           f"{completed.stderr.strip()[:200]}")
    return predicted


def passes_between(tle_path: Path, satellite: str, window_start: int, window_end: int,
                   predict_command: str = "predict") -> Iterator[PredictedPass]:
    """All passes that start at or after window_start and end by window_end.

    A pass already under way at window_start is skipped: it would only give half a picture and
    its `at` job would start immediately.
    """
    search_from = window_start
    for _ in range(MAX_PASSES_PER_SATELLITE):
        predicted = next_pass(tle_path, satellite, search_from, predict_command)
        if predicted is None or predicted.end_unix > window_end:
            return
        if predicted.end_unix < search_from:
            # predict went backwards - stop rather than loop forever
            return
        if predicted.start_unix >= window_start:
            yield predicted
        # one minute after the end, like schedule_captures.sh
        search_from = predicted.end_unix + 60
