"""Device locks and memory bookkeeping while jobs run.

What it does:
    DeviceLocks   one lock file per device in $NOAA_HOME/tmp/station/locks/ (sdr.lock,
                  mount.lock, ...). A job holds the locks of its devices during prepare and
                  acquire, so even a job started by hand cannot grab a receiver that is
                  recording. The kernel releases the lock if the job dies, so it never sticks.
    MemoryLedger  one file per running job in $NOAA_HOME/tmp/station/running/ with its
                  memory_mb. Before the heavy `process` step a job waits until its memory fits
                  in the budget next to the other running jobs. Entries of jobs whose process
                  has gone are ignored.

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
from pathlib import Path
from typing import IO, Callable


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
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        for device in sorted(self.devices):   # always the same order, so two jobs cannot deadlock
            if not self.lock_one(device):
                self.busy_device = device
                self.release()
                return self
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
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class MemoryLedger:
    """Which jobs are running and how much memory each said it needs."""

    def __init__(self, state_dir: Path) -> None:
        self.running_dir = state_dir / "running"

    def register(self, job_id: str, memory_mb: int) -> None:
        self.running_dir.mkdir(parents=True, exist_ok=True)
        entry = {"job_id": job_id, "memory_mb": memory_mb, "pid": os.getpid()}
        (self.running_dir / f"{job_id}.json").write_text(json.dumps(entry), encoding="utf-8")

    def unregister(self, job_id: str) -> None:
        (self.running_dir / f"{job_id}.json").unlink(missing_ok=True)

    def others_memory_mb(self, job_id: str) -> int:
        """Memory claimed by other jobs that are still alive."""
        total = 0
        if not self.running_dir.is_dir():
            return total
        for path in self.running_dir.glob("*.json"):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if entry.get("job_id") == job_id or not process_is_alive(int(entry.get("pid", 0))):
                continue
            total += int(entry.get("memory_mb", 0))
        return total

    def wait_for_room(self, job_id: str, memory_mb: int, budget_mb: int, max_wait_seconds: int,
                      sleep: Callable[[float], None] = time.sleep) -> tuple[bool, int]:
        """Wait until memory_mb fits next to the others. Returns (fitted, seconds waited)."""
        waited = 0
        while self.others_memory_mb(job_id) + memory_mb > budget_mb:
            if waited >= max_wait_seconds:
                return False, waited
            sleep(15)
            waited += 15
        return True, waited
