"""The plugin scheduler: plan, resolve clashes, queue `at` jobs and fill the Passes page.

What it does, in order:
    1. Forget its own jobs that have not started yet: removes their `at` jobs (queue "p" only)
       and their predict_passes rows (only rows matching its job records exactly). Jobs of the
       classic scheduler, of other programs and rows added by hand are never touched.
    2. Ask the plan source for candidate events from now until the end of the last day to
       schedule (DAYS_TO_SCHEDULE_PASSES, like schedule.sh).
    3. Resolve clashes (station/clashes.py); rows it does not own count as "SDR busy".
    4. For each kept event: queue `cd $NOAA_HOME && python3 -m station run <job id>` with `at`,
       add the predict_passes row, and save the job record.
    With dry_run nothing is changed: the plan is only printed and logged.

    Re-planning everything each run (instead of only adding new days like schedule.sh) keeps
    the schedule right when TLEs or plugin settings change. A pass removed on the web panel's
    admin page is planned again at the next run, as with `schedule.sh -x`.

Inputs:
    A StationContext, a plan source, the at queue, the database and the job ledger.

Example:
    report = Scheduler(context, LocalPlanSource(context.station, context.log), AtQueue(),
                       PassDatabase(context.station.db_file), JobLedger(context.station.state_dir)).run()
    print(len(report.kept), "jobs scheduled")
"""
from __future__ import annotations

import datetime
import shlex
import time
from dataclasses import dataclass, field

from station.atqueue import AtQueue
from station.clashes import Reservation, resolve_clashes
from station.context import StationContext
from station.database import PassDatabase
from station.jobs import STATE_SCHEDULED, JobLedger, JobRecord
from station.models import Event, describe_time
from station.plan_sources import PlanSource

# A job starting within this many seconds is left alone: `at` may already be starting it.
LEAVE_ALONE_SECONDS = 60
KEEP_FINISHED_RECORDS_DAYS = 14


@dataclass
class ScheduleReport:
    kept: list[Event] = field(default_factory=list)
    dropped: list[tuple[Event, str]] = field(default_factory=list)
    removed_jobs: int = 0
    failed: list[tuple[Event, str]] = field(default_factory=list)


def end_of_schedule_window(now_unix: int, days_to_schedule: int) -> int:
    """23:59:59 local time on the last day; today counts as day 1 (as in schedule.sh)."""
    last_day = datetime.date.fromtimestamp(now_unix) + datetime.timedelta(days=max(days_to_schedule, 1) - 1)
    end_of_day = datetime.datetime.combine(last_day, datetime.time(23, 59, 59))
    return int(time.mktime(end_of_day.timetuple()))


class Scheduler:
    def __init__(self, context: StationContext, plan_source: PlanSource, at_queue: AtQueue,
                 database: PassDatabase, ledger: JobLedger, dry_run: bool = False,
                 now_unix: int | None = None) -> None:
        self.context = context
        self.station = context.station
        self.log = context.log
        self.plan_source = plan_source
        self.at_queue = at_queue
        self.database = database
        self.ledger = ledger
        self.dry_run = dry_run
        self.now_unix = now_unix if now_unix is not None else int(time.time())

    def run(self) -> ScheduleReport:
        report = ScheduleReport()
        mode = "dry run - nothing will be changed" if self.dry_run else "live"
        window_end = end_of_schedule_window(self.now_unix, self.station.days_to_schedule)
        self.log.info(f"Plugin scheduler starting ({mode}), plan source '{self.plan_source.name}', "
                      f"planning until {describe_time(window_end)}")

        if not self.dry_run:
            report.removed_jobs = self.remove_own_future_jobs()
            self.ledger.forget_old_records(KEEP_FINISHED_RECORDS_DAYS, self.now_unix)

        enabled = self.context.enabled_plugins()
        if not enabled:
            self.log.warn("No plugins are enabled - nothing to schedule (see config/plugins.yml)")
            return report

        candidates = self.plan_source.events(enabled, self.now_unix, window_end)
        self.log.info(f"{len(candidates)} candidate event(s) from {len(enabled)} enabled plugin(s)")
        kept, dropped = resolve_clashes(candidates, self.reservations(),
                                        self.station.plugins_file.memory_budget_mb,
                                        self.station.plugins_file.job_gap_seconds)
        report.kept, report.dropped = kept, dropped
        for event, reason in dropped:
            self.log.info(f"Not scheduling {event.plugin_name} {event.target_name} at "
                          f"{describe_time(event.start_unix)} ({event.max_elevation} deg): {reason}")
        for event in kept:
            self.schedule_event(event, report)
        self.log.info(f"Plugin scheduler done: {len(report.kept) - len(report.failed)} scheduled, "
                      f"{len(dropped)} dropped because of clashes, {len(report.failed)} failed")
        return report

    def is_replaceable(self, record: JobRecord) -> bool:
        """Our own job that has not started and is not about to start."""
        event = record.get_event()
        return record.state == STATE_SCHEDULED and event.start_unix > self.now_unix + LEAVE_ALONE_SECONDS

    def remove_own_future_jobs(self) -> int:
        """Remove our not-yet-started jobs: their at job, their row, their record."""
        removed = 0
        waiting_ids = self.at_queue.job_ids()
        for record in self.ledger.all_records():
            if not self.is_replaceable(record):
                continue
            event = record.get_event()
            if record.at_job_id in waiting_ids:
                self.at_queue.remove(record.at_job_id)
            self.database.delete_predicted_pass(event.start_unix, event.target_name, record.at_job_id)
            self.ledger.delete(record.job_id)
            removed += 1
        unknown_ids = waiting_ids - {record.at_job_id for record in self.ledger.all_records()}
        if unknown_ids:
            self.log.warn(f"at queue '{self.at_queue.queue_letter}' holds job(s) {sorted(unknown_ids)} "
                          f"that have no job record; leaving them alone")
        if removed:
            self.log.info(f"Removed {removed} of the plugin scheduler's own future job(s) to plan afresh")
        return removed

    def reservations(self) -> list[Reservation]:
        """Time already taken: rows we do not own, plus our own jobs we are not replacing."""
        replaceable = {}
        own_kept = []
        for record in self.ledger.all_records():
            event = record.get_event()
            if self.is_replaceable(record):
                replaceable[(event.start_unix, event.target_name, record.at_job_id)] = record
            elif event.end_unix > self.now_unix:
                own_kept.append(record)

        reservations = []
        own_keys = {(r.get_event().start_unix, r.get_event().target_name, r.at_job_id) for r in own_kept}
        for row in self.database.rows_ending_after(self.now_unix):
            key = (row["pass_start"], row["sat_name"], row["at_job_id"])
            if key in replaceable or key in own_keys:
                continue
            reservations.append(Reservation(row["sat_name"], row["pass_start"], row["pass_end"]))
        for record in own_kept:
            event = record.get_event()
            reservations.append(Reservation(f"{event.plugin_name} {event.target_name}", event.start_unix,
                                            event.end_unix, list(event.devices)))
        return reservations

    def run_command(self, event: Event) -> str:
        noaa_home = shlex.quote(str(self.station.noaa_home))
        return f"cd {noaa_home} && python3 -m station run {shlex.quote(event.job_id)}"

    def schedule_event(self, event: Event, report: ScheduleReport) -> None:
        """Queue one kept event (or just describe it in a dry run)."""
        description = (f"{event.plugin_name} {event.target_name} at {describe_time(event.start_unix)} until "
                       f"{describe_time(event.end_unix)}, {event.max_elevation} deg, job {event.job_id}")
        if self.dry_run:
            self.log.info(f"Would schedule {description}")
            return

        send_mail = not self.station.disable_at_mail
        at_job_id, at_output = self.at_queue.submit(self.run_command(event), event.start_unix, send_mail)
        if at_job_id is None:
            self.log.warn(f"Could not queue {description}: {at_output}")
            report.failed.append((event, at_output))
            return
        if not self.database.insert_predicted_pass(event, at_job_id):
            # someone else's row has this exact start time; give the slot up rather than overwrite it
            self.at_queue.remove(at_job_id)
            self.log.warn(f"Not scheduling {description}: predict_passes already has a row starting then")
            report.failed.append((event, "row exists"))
            return
        self.ledger.save(JobRecord(job_id=event.job_id, plugin_name=event.plugin_name,
                                   event=event.to_dict(), at_job_id=at_job_id))
        self.log.info(f"Scheduled {description} (at job {at_job_id})")
