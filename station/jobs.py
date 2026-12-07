"""Job records: the core's own list of the jobs it created.

What it does:
    Every job the scheduler queues gets a small JSON file in
    $NOAA_HOME/tmp/station/jobs/<job id>.json holding the event, the `at` job number and the
    state (scheduled, running, finished, failed). This list is how the core knows which `at`
    jobs and predict_passes rows are its own - it only ever removes what is written here.
    Each job also gets a folder $NOAA_HOME/tmp/station/jobs/<job id>/ with the step result
    files (prepare.json, acquire.json, process.json) and the step output (prepare.log, ...),
    which is the first place to look when a job went wrong.

Inputs:
    The core's state folder (StationConfig.state_dir).

Example:
    ledger = JobLedger(station.state_dir)
    ledger.save(JobRecord(job_id=event.job_id, plugin_name="meteor-lrpt", event=event.to_dict()))
    for record in ledger.all_records():
        print(record.job_id, record.state)
"""
from __future__ import annotations

import json
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from station.files import write_file_atomically
from station.models import Event

STATE_SCHEDULED = "scheduled"
STATE_RUNNING = "running"
STATE_FINISHED = "finished"
STATE_FAILED = "failed"


@dataclass
class JobRecord:
    job_id: str
    plugin_name: str
    event: dict[str, Any]
    at_job_id: int = 0
    state: str = STATE_SCHEDULED
    created_unix: int = field(default_factory=lambda: int(time.time()))
    message: str = ""
    steps: dict[str, Any] = field(default_factory=dict)

    def get_event(self) -> Event:
        return Event.from_dict(self.event)


class JobLedger:
    """Read and write job records."""

    def __init__(self, state_dir: Path) -> None:
        self.jobs_dir = state_dir / "jobs"

    def record_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.json"

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / job_id

    def save(self, record: JobRecord) -> None:
        """Write the record atomically and flushed to the card (a half-written or lost file would
        lose track of a job). Every write has its own temporary file (see station/files.py)."""
        write_file_atomically(self.record_path(record.job_id), json.dumps(asdict(record), indent=2) + "\n")

    def load(self, job_id: str) -> JobRecord | None:
        path = self.record_path(job_id)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return JobRecord(**data)

    def all_records(self) -> list[JobRecord]:
        if not self.jobs_dir.is_dir():
            return []
        records = []
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                records.append(JobRecord(**json.loads(path.read_text(encoding="utf-8"))))
            except (ValueError, TypeError):
                continue
        return records

    def delete(self, job_id: str) -> None:
        """Forget a job: its record, its folder and its run lock file (station/resources.py JobLock)."""
        self.record_path(job_id).unlink(missing_ok=True)
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
        (self.jobs_dir.parent / "locks" / "jobs" / f"{job_id}.lock").unlink(missing_ok=True)

    def forget_old_records(self, older_than_days: int, now_unix: int) -> int:
        """Remove finished/failed records older than the given number of days."""
        cutoff = now_unix - older_than_days * 86400
        removed = 0
        for record in self.all_records():
            if record.state in (STATE_FINISHED, STATE_FAILED) and record.get_event().end_unix < cutoff:
                self.delete(record.job_id)
                removed += 1
        return removed
