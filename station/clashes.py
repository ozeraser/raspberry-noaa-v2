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

    Reservations are time that is already taken: rows in predict_passes that this core did not
    create (the classic scheduler, a separate recorder, a pass added by hand), treated as using
    the SDR so the core never double-books the receiver - and it never removes them - plus the
    core's own jobs that are already running or about to start. Those own jobs also carry their
    memory, so a new job is not planned into memory that a queued job will be using.

    The memory check adds up only the jobs that really run at the same moment (the highest
    total at any one time), not every job that touches the candidate's window.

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
    # memory the reserved job will use (0 = unknown or none) and when it uses it; the memory
    # window of one of our own jobs runs on after the pass while it processes
    memory_mb: int = 0
    memory_start_unix: int = 0
    memory_end_unix: int = 0

    def memory_window(self) -> tuple[int, int]:
        start = self.memory_start_unix or self.start_unix
        end = self.memory_end_unix or self.end_unix
        return start, end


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


def peak_memory_use(window_start: int, window_end: int,
                    users: list[tuple[int, int, int, str]]) -> tuple[int, list[str]]:
    """Highest total memory of `users` running at the same moment inside the window.

    users: (start, end, memory_mb, label) with end exclusive. The total can only go up when a
    user starts, so it is enough to look at the window start and at every start inside it.
    Returns (highest total in MB, labels of the users running at that moment).
    """
    moments = [window_start] + [start for start, _, _, _ in users if window_start < start < window_end]
    best_total, best_labels = 0, []
    for moment in moments:
        running = [(memory_mb, label) for start, end, memory_mb, label in users if start <= moment < end]
        total = sum(memory_mb for memory_mb, _ in running)
        if total > best_total:
            best_total, best_labels = total, [label for _, label in running]
    return best_total, best_labels


def memory_clash(candidate: Event, kept: list[Event], memory_budget_mb: int,
                 reservations: list[Reservation] | None = None) -> str:
    """Why the candidate would not fit in memory next to the jobs running with it, or ''.

    Counts the kept candidates and the reservations that carry memory (our own queued or
    running jobs), at the busiest moment of the candidate's memory window.
    """
    candidate_start, candidate_end = memory_window(candidate)
    users = []
    for other in kept:
        other_start, other_end = memory_window(other)
        if windows_overlap(candidate_start, candidate_end, other_start, other_end):
            users.append((other_start, other_end, other.memory_mb,
                          f"{other.plugin_name} {other.target_name} ({other.memory_mb} MB)"))
    for reservation in reservations or []:
        reserved_start, reserved_end = reservation.memory_window()
        if reservation.memory_mb > 0 and windows_overlap(candidate_start, candidate_end, reserved_start, reserved_end):
            users.append((reserved_start, reserved_end, reservation.memory_mb,
                          f"'{reservation.label}' ({reservation.memory_mb} MB, already queued)"))
    used_mb, labels = peak_memory_use(candidate_start, candidate_end, users)
    if candidate.memory_mb + used_mb <= memory_budget_mb:
        return ""
    return (f"needs {candidate.memory_mb} MB while {', '.join(labels)} may still be running; "
            f"together that is more than the {memory_budget_mb} MB budget")


def resolve_clashes(events: list[Event], reservations: list[Reservation], memory_budget_mb: int,
                    gap_seconds: int) -> tuple[list[Event], list[tuple[Event, str]]]:
    """Return (kept events in time order, [(dropped event, reason)])."""
    kept: list[Event] = []
    dropped: list[tuple[Event, str]] = []
    for candidate in sorted(events, key=rank_key):
        reason = device_clash(candidate, kept, reservations, gap_seconds)
        if not reason:
            reason = memory_clash(candidate, kept, memory_budget_mb, reservations)
        if reason:
            dropped.append((candidate, reason))
        else:
            kept.append(candidate)
    kept.sort(key=lambda event: event.start_unix)
    return kept, dropped
