"""The core's own `at` queue.

What it does:
    Jobs are queued with `at`, as the classic scripts do, but always in queue "p" (for plugins).
    The classic scheduler uses the default queue "a" and the old ISS recorder used "i", so
    listing or removing jobs here can never touch theirs. On top of that the core only removes
    job numbers it wrote down in its own job records (station/jobs.py).

    Failures are reported, never hidden: job_ids() returns None when `atq` could not be run
    or failed, and remove() returns False when the job may still be queued. The scheduler only
    forgets a job (record and pass row) when its `at` job is known to be gone.

Inputs:
    The `at`, `atq` and `atrm` programs on PATH.

Example:
    queue = AtQueue()
    at_job_id = queue.submit("cd /home/pi/raspberry-noaa-v2 && python3 -m station run X", 1764762182, send_mail=False)
    queue.job_ids()        # {17, 18}, or None when atq failed
    queue.remove(17)       # True: job 17 is no longer queued
"""
from __future__ import annotations

import re
import subprocess
import time

QUEUE_LETTER = "p"
JOB_LINE_PATTERN = re.compile(r"job (\d+) at")


class AtQueue:
    """Submit, list and remove jobs in queue 'p' only."""

    def __init__(self, queue_letter: str = QUEUE_LETTER) -> None:
        self.queue_letter = queue_letter
        # what went wrong the last time a command failed (for log messages)
        self.last_error = ""

    def submit(self, command: str, run_at_unix: int, send_mail: bool) -> tuple[int | None, str]:
        """Queue `command` for the minute of run_at_unix. Returns (job number or None, at's output)."""
        # at -t takes local time as [[CC]YY]MMDDhhmm; at runs jobs at the start of the minute
        run_at = time.strftime("%Y%m%d%H%M", time.localtime(run_at_unix))
        arguments = ["at", "-q", self.queue_letter, "-t", run_at]
        if not send_mail:
            arguments.append("-M")
        try:
            completed = subprocess.run(arguments, input=command + "\n", capture_output=True,
                                       text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, str(error)
        output = (completed.stdout + completed.stderr).strip()
        match = JOB_LINE_PATTERN.search(output)
        return (int(match.group(1)) if match else None), output

    def job_ids(self) -> set[int] | None:
        """Job numbers waiting in our queue, or None when the queue could not be listed."""
        try:
            completed = subprocess.run(["atq", "-q", self.queue_letter], capture_output=True,
                                       text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.last_error = f"atq could not be run: {error}"
            return None
        if completed.returncode != 0:
            self.last_error = f"atq failed with code {completed.returncode}: {completed.stderr.strip()}"
            return None
        job_ids = set()
        for line in completed.stdout.splitlines():
            columns = line.split()
            if columns and columns[0].isdigit():
                job_ids.add(int(columns[0]))
        return job_ids

    def remove(self, at_job_id: int) -> bool:
        """Remove one job of our queue. True when the job is no longer queued afterwards.

        A job that is not in our queue (already run, or removed on the web panel) counts as
        removed. False means the queue could not be read or `atrm` failed, so the job may
        still run.
        """
        waiting_ids = self.job_ids()
        if waiting_ids is None:
            return False
        if at_job_id not in waiting_ids:
            return True
        try:
            completed = subprocess.run(["atrm", str(at_job_id)], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.last_error = f"atrm {at_job_id} could not be run: {error}"
            return False
        if completed.returncode != 0:
            self.last_error = f"atrm {at_job_id} failed with code {completed.returncode}: {completed.stderr.strip()}"
            return False
        return True
