"""Device locks and memory bookkeeping while jobs run.

What it does:
    DeviceLocks   one lock file per device in $NOAA_HOME/tmp/station/locks/ (sdr.lock,
                  mount.lock, ...). A job holds the locks of its devices during prepare and
                  acquire, so even a job started by hand cannot grab a receiver that is
                  recording. The kernel releases the lock if the job dies, so it never sticks.
    MemoryLedger  one file per running job in $NOAA_HOME/tmp/station/running/ with its
                  memory_mb. Before the heavy `process` step a job waits until its memory fits
                  in the budget next to the other running jobs. Entries of jobs whose process
                  has gone are ignored; an entry also remembers when its process started, so a
                  new process that happens to get the same process number does not keep a dead
                  job's entry alive. Entries are written atomically, and registering and
                  checking happen under one lock, so two jobs never decide at the same moment.
    JobLock       one lock file per job in $NOAA_HOME/tmp/station/locks/jobs/, held by the
                  runner for the whole job, so the same job can never run twice at once
                  (a duplicate `at` job, or `station run` typed by hand while it is running).

Inputs:
    The state folder, device names, the memory budget.

Example:
    with DeviceLocks(station.state_dir, ["sdr"], "meteor-lrpt-20261203-114302") as locks:
        if not locks.acquired:
            print("busy:", locks.busy_device)
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Callable, Iterator

from station.files import write_file_atomically


class DeviceLocks:
    """Hold an exclusive lock per device; `acquired` says whether all were obtained."""

    def __init__(self, state_dir: Path, devices: list[str], job_id: str,
                 wait_seconds: int = 60, sleep: Callable[[float], None] = time.sleep) -> None:
        self.locks_dir = state_dir / "locks"
        self.devices = devices
        self.job_id = job_id
        self.wait_seconds = wait_seconds
        self.sleep = sleep
        self.handles: list[IO[str]] = []
        self.acquired = False
        self.busy_device = ""

    def __enter__(self) -> "DeviceLocks":
        try:
            self.locks_dir.mkdir(parents=True, exist_ok=True)
            for device in sorted(self.devices):   # always the same order, so two jobs cannot deadlock
                if not self.lock_one(device):
                    self.busy_device = device
                    self.release()
                    return self
        except BaseException:
            # `with` does not call __exit__ when __enter__ fails: free the locks already taken
            self.release()
            raise
        self.acquired = True
        return self

    def lock_one(self, device: str) -> bool:
        """Try for up to wait_seconds: the previous job may still be closing the device."""
        handle = open(self.locks_dir / f"{device}.lock", "a+", encoding="utf-8")
        deadline = time.time() + self.wait_seconds
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    handle.close()
                    return False
                self.sleep(2)
            except BaseException:
                handle.close()
                raise
        handle.seek(0)
        handle.truncate()
        handle.write(f"{self.job_id} pid {os.getpid()}\n")
        handle.flush()
        self.handles.append(handle)
        return True

    def holder_of(self, device: str) -> str:
        """Who holds a device lock (for the log message)."""
        try:
            return (self.locks_dir / f"{device}.lock").read_text(encoding="utf-8").strip() or "unknown"
        except OSError:
            return "unknown"

    def release(self) -> None:
        for handle in self.handles:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        self.handles = []

    def __exit__(self, *exception_info: object) -> None:
        self.release()


def process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def process_start_time(pid: int) -> str | None:
    """When a process started (clock ticks since boot, /proc/PID/stat field 22), or None.

    Together with the process number this tells one process from a later one that was given
    the same number.
    """
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # the program name (field 2) is in brackets and may hold spaces; the rest follows ")"
        fields_after_name = stat_text.rsplit(")", 1)[1].split()
        return fields_after_name[19]
    except (OSError, IndexError):
        return None


def entry_process_is_alive(entry: dict) -> bool:
    """The process that wrote a ledger entry is still the same, running process."""
    try:
        pid = int(entry.get("pid", 0))
    except (TypeError, ValueError):
        return False
    if not process_is_alive(pid):
        return False
    recorded_start = entry.get("pid_start")
    current_start = process_start_time(pid)
    if recorded_start is None or current_start is None:
        return True
    return str(recorded_start) == current_start


@contextmanager
def exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive flock on lock_path while the `with` block runs."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class MemoryLedger:
    """Which jobs are running and how much memory each said it needs."""

    def __init__(self, state_dir: Path) -> None:
        self.running_dir = state_dir / "running"
        self.lock_path = self.running_dir / ".ledger.lock"

    def register(self, job_id: str, memory_mb: int) -> None:
        entry = {"job_id": job_id, "memory_mb": memory_mb, "pid": os.getpid(),
                 "pid_start": process_start_time(os.getpid())}
        with exclusive_lock(self.lock_path):
            write_file_atomically(self.running_dir / f"{job_id}.json", json.dumps(entry))

    def unregister(self, job_id: str) -> None:
        with exclusive_lock(self.lock_path):
            (self.running_dir / f"{job_id}.json").unlink(missing_ok=True)

    def others_memory_mb(self, job_id: str) -> int:
        """Memory claimed by other jobs that are still alive."""
        total = 0
        if not self.running_dir.is_dir():
            return total
        for path in self.running_dir.glob("*.json"):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                memory_mb = int(entry.get("memory_mb", 0))
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if entry.get("job_id") == job_id or not entry_process_is_alive(entry):
                continue
            total += memory_mb
        return total

    def wait_for_room(self, job_id: str, memory_mb: int, budget_mb: int, max_wait_seconds: int,
                      sleep: Callable[[float], None] = time.sleep) -> tuple[bool, int]:
        """Wait until memory_mb fits next to the others. Returns (fitted, seconds waited).

        Each check is made under the ledger lock, so no job registers half-way through it.
        """
        waited = 0
        while True:
            with exclusive_lock(self.lock_path):
                fits = self.others_memory_mb(job_id) + memory_mb <= budget_mb
            if fits:
                return True, waited
            if waited >= max_wait_seconds:
                return False, waited
            sleep(15)
            waited += 15


class JobLock:
    """Exclusive lock for one job id, held by the runner for the whole job.

    Example:
        lock = JobLock(station.state_dir, "meteor-lrpt-20261203-114302")
        if not lock.acquire():
            print("already running:", lock.holder())
    """

    def __init__(self, state_dir: Path, job_id: str) -> None:
        self.path = state_dir / "locks" / "jobs" / f"{job_id}.lock"
        self.handle: IO[str] | None = None

    def acquire(self) -> bool:
        """Take the lock without waiting. False when another runner holds it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()}\n")
        handle.flush()
        self.handle = handle
        return True

    def holder(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8").strip() or "unknown"
        except OSError:
            return "unknown"

    def release(self) -> None:
        if self.handle is not None:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None
        # the file itself stays: removing it here could let two runners lock different files
        # (JobLedger.delete removes it together with the job record)
