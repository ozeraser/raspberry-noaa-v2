"""Clash resolution: decide which of the candidate events can really run.

What it does:
    Two jobs that need the same device (one SDR, one telescope mount...) can never overlap,
    and jobs running at the same time must fit in the memory budget (a Pi Zero 2 W has 512 MB).
    Candidates are taken best first and each one is kept only if it fits with those already
    kept. "Best" is the rule from docs/plugins.md:
        1. higher plugin priority wins,
        2. then the higher pass (larger maximum elevation),
        3. then the earlier one.

    Device windows run from when the `at` job starts (start of the minute) to the end of the
    pass plus a gap (job_gap_seconds). Memory windows also cover the processing time after the
    pass (process_minutes from plugin.yaml), because decoding is what uses the memory.

    Reservations are rows in predict_passes that this core did not create (the classic
    scheduler, a separate recorder, a pass added by hand). They are treated as using the SDR,
    so the core never double-books the receiver - and it never removes them.

Inputs:
    Candidate events, reservations, the memory budget and the gap in seconds.

Example:
    kept, dropped = resolve_clashes(events, reservations, memory_budget_mb=300, gap_seconds=120)
    for event, reason in dropped:
        print(event.job_id, reason)
"""
from __future__ import annotations

from dataclasses import dataclass, field

from station.models import Event, describe_time

# Rows we did not create are assumed to be radio recordings.
RESERVATION_DEVICES = ["sdr"]


@dataclass
class Reservation:
    """Time already taken by something else (a predict_passes row the core does not own)."""

    label: str
    start_unix: int
    end_unix: int
    devices: list[str] = field(default_factory=lambda: list(RESERVATION_DEVICES))


def rank_key(event: Event) -> tuple[int, int, int]:
    """Sort key: higher priority first, then higher pass, then earlier start."""
    return (-event.priority, -event.max_elevation, event.start_unix)


def windows_overlap(first_start: int, first_end: int, second_start: int, second_end: int) -> bool:
    """True when [first_start, first_end) and [second_start, second_end) share any time."""
    return first_start < second_end and second_start < first_end


def device_window(event: Event, gap_seconds: int) -> tuple[int, int]:
    return event.at_start_unix, event.end_unix + gap_seconds


def memory_window(event: Event) -> tuple[int, int]:
    return event.at_start_unix, event.busy_until_unix


def shared_devices(first: list[str], second: list[str]) -> list[str]:
    return [device for device in first if device in second]


def device_clash(candidate: Event, kept: list[Event], reservations: list[Reservation],
                 gap_seconds: int) -> str:
    """Why the candidate cannot have its devices, or '' when it can."""
    candidate_start, candidate_end = device_window(candidate, gap_seconds)
    for other in kept:
        devices = shared_devices(candidate.devices, other.devices)
        other_start, other_end = device_window(other, gap_seconds)
        if devices and windows_overlap(candidate_start, candidate_end, other_start, other_end):
            return (f"needs the {', '.join(devices)} during {other.plugin_name} {other.target_name} "
                    f"at {describe_time(other.start_unix)} (priority {other.priority}, {other.max_elevation} deg)")
    for reservation in reservations:
        devices = shared_devices(candidate.devices, reservation.devices)
        reserved_start = reservation.start_unix - gap_seconds
        reserved_end = reservation.end_unix + gap_seconds
        if devices and windows_overlap(candidate_start, candidate_end, reserved_start, reserved_end):
            return (f"needs the {', '.join(devices)} during '{reservation.label}' at "
                    f"{describe_time(reservation.start_unix)}, which was scheduled by something else")
    return ""


def memory_clash(candidate: Event, kept: list[Event], memory_budget_mb: int) -> str:
    """Why the candidate would not fit in memory next to overlapping kept jobs, or ''.

    Every kept job whose memory window overlaps the candidate's is counted, even when those jobs
    do not overlap each other - simple and on the safe side.
    """
    candidate_start, candidate_end = memory_window(candidate)
    overlapping = [other for other in kept
                   if windows_overlap(candidate_start, candidate_end, *memory_window(other))]
    used_mb = sum(other.memory_mb for other in overlapping)
    if candidate.memory_mb + used_mb <= memory_budget_mb:
        return ""
    names = ", ".join(f"{other.plugin_name} {other.target_name} ({other.memory_mb} MB)" for other in overlapping)
    return (f"needs {candidate.memory_mb} MB while {names} may still be running; "
            f"together that is more than the {memory_budget_mb} MB budget")


def resolve_clashes(events: list[Event], reservations: list[Reservation], memory_budget_mb: int,
                    gap_seconds: int) -> tuple[list[Event], list[tuple[Event, str]]]:
    """Return (kept events in time order, [(dropped event, reason)])."""
    kept: list[Event] = []
    dropped: list[tuple[Event, str]] = []
    for candidate in sorted(events, key=rank_key):
        reason = device_clash(candidate, kept, reservations, gap_seconds)
        if not reason:
            reason = memory_clash(candidate, kept, memory_budget_mb)
        if reason:
            dropped.append((candidate, reason))
        else:
            kept.append(candidate)
    kept.sort(key=lambda event: event.start_unix)
    return kept, dropped
