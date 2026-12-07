"""One-off help when switching a station from the classic scheduler to the plugin scheduler.

What it does:
    The classic scheduler (scripts/schedule.sh) queues receive_meteor.sh jobs in the default
    `at` queue "a" for up to DAYS_TO_SCHEDULE_PASSES days. After switching to
    scheduler_engine: plugins those jobs would still run next to the plugin jobs. This removes
    exactly those: `at` jobs in queue "a" whose command runs scripts/receive_meteor.sh, and the
    predict_passes rows carrying their job numbers. A row is only deleted once `atrm` removed
    its job: a job that is still queued keeps its row, so the plugin scheduler does not plan a
    pass over it. Nothing else is touched. It only runs when
    a person asks for it (`python3 -m station clear-classic`); the scheduler never calls it.

Inputs:
    The `atq`, `at -c` and `atrm` programs and the web panel database.

Example:
    python3 -m station clear-classic --dry-run     # show what would be removed
    python3 -m station clear-classic
"""
from __future__ import annotations

import subprocess

from station.database import PassDatabase
from station.log import StationLog

CLASSIC_QUEUE = "a"
CLASSIC_SCRIPT_MARKER = "/scripts/receive_meteor.sh"


def classic_job_ids() -> list[int]:
    """Job numbers in queue 'a' whose command runs receive_meteor.sh."""
    try:
        listing = subprocess.run(["atq", "-q", CLASSIC_QUEUE], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    job_ids = []
    for line in listing.splitlines():
        columns = line.split()
        if not columns or not columns[0].isdigit():
            continue
        job_id = int(columns[0])
        try:
            job_text = subprocess.run(["at", "-c", str(job_id)], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        if CLASSIC_SCRIPT_MARKER in job_text:
            job_ids.append(job_id)
    return job_ids


def clear_classic_schedule(database: PassDatabase, log: StationLog, dry_run: bool) -> int:
    """Remove the classic METEOR jobs and their rows. Returns how many jobs were found."""
    job_ids = classic_job_ids()
    if not job_ids:
        log.info("No classic receive_meteor.sh jobs are queued")
        return 0
    for job_id in job_ids:
        if dry_run:
            log.info(f"Would remove classic at job {job_id} and its predict_passes row")
            continue
        try:
            completed = subprocess.run(["atrm", str(job_id)], capture_output=True, text=True, timeout=30)
            atrm_problem = ""
            if completed.returncode != 0:
                atrm_problem = f"atrm failed with code {completed.returncode}: {completed.stderr.strip()}"
        except (OSError, subprocess.TimeoutExpired) as error:
            atrm_problem = f"atrm could not be run: {error}"
        if atrm_problem:
            log.error(f"Could not remove classic at job {job_id} ({atrm_problem}); keeping its predict_passes row")
            continue
        with database.transaction() as connection:
            connection.execute("DELETE FROM predict_passes WHERE at_job_id = ?", (job_id,))
        log.info(f"Removed classic at job {job_id} and its predict_passes row")
    return len(job_ids)
