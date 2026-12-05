"""Tests: the scheduler only ever removes the `at` jobs and predict_passes rows it created.

Uses the fake at/atq/atrm (station/tests/fake_tools) and a database built from the repo's real
migrations. Other queues ("a" classic, "i" old ISS recorder) and other rows must survive.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_ownership -v
"""
from __future__ import annotations

import subprocess
import time
import unittest

from station.atqueue import AtQueue
from station.database import PassDatabase
from station.jobs import STATE_RUNNING, JobLedger
from station.models import Event
from station.plan_sources import PlanSource
from station.scheduler import Scheduler
from station.tests.helpers import TOY_ACQUIRE, TOY_PLUGIN_YAML, FakeToolsOnPath, TestStation

NOW = int(time.time()) - (int(time.time()) % 60)


class StaticPlanSource(PlanSource):
    """Hands back a fixed list of events (copied each time, as a real source makes new ones)."""

    name = "static"

    def __init__(self, events: list[Event]) -> None:
        self.template = events

    def events(self, enabled_plugins, window_start, window_end):
        return [Event.from_dict(event.to_dict()) for event in self.template]


def toy_event(start_offset: int, target_name: str = "METEOR-M2 3", max_elevation: int = 40) -> Event:
    return Event(plugin_name="toy", target_type="satellite_pass", target_name=target_name,
                 start_unix=NOW + start_offset, end_unix=NOW + start_offset + 600, max_elevation=max_elevation,
                 start_azimuth=10, azimuth_at_max=100, priority=5, devices=["sdr"], memory_mb=50)


class OwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.station.add_plugin("toy", TOY_PLUGIN_YAML, {"acquire": TOY_ACQUIRE})
        self.fake_tools = FakeToolsOnPath(self.station)
        self.fake_tools.__enter__()
        self.context = self.station.context()
        self.ledger = JobLedger(self.context.station.state_dir)
        self.database = PassDatabase(self.station.db_path)
        self.add_foreign_jobs_and_rows()

    def tearDown(self) -> None:
        self.fake_tools.__exit__()
        self.station.cleanup()

    def add_foreign_jobs_and_rows(self) -> None:
        """A classic job (queue a), an old ISS recorder job (queue i), and their rows."""
        environment = self.station.environment()
        for queue, offset in (("a", 20000), ("i", 30000)):
            stamp = time.strftime("%Y%m%d%H%M", time.localtime(NOW + offset))
            subprocess.run(["at", "-q", queue, "-t", stamp], input="echo foreign", text=True,
                           capture_output=True, env=environment, check=True)
        self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, at_job_id) "
                             "VALUES ('METEOR-M2 4', ?, ?, 50, 1, 1)", (NOW + 20000, NOW + 20600))
        self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, at_job_id) "
                             "VALUES ('ISS (ZARYA)', ?, ?, 30, 1, 2)", (NOW + 30000, NOW + 30600))

    def scheduler(self, events: list[Event], dry_run: bool = False) -> Scheduler:
        return Scheduler(self.context, StaticPlanSource(events), AtQueue(), self.database, self.ledger,
                         dry_run=dry_run, now_unix=NOW)

    def foreign_state(self):
        jobs = {job_id: job for job_id, job in self.station.at_jobs().items() if job["queue"] != "p"}
        rows = self.station.query("SELECT * FROM predict_passes WHERE sat_name != 'METEOR-M2 3' ORDER BY pass_start")
        return jobs, rows

    def own_jobs(self):
        return {job_id: job for job_id, job in self.station.at_jobs().items() if job["queue"] == "p"}

    def test_schedule_adds_own_jobs_rows_and_records(self) -> None:
        report = self.scheduler([toy_event(3600), toy_event(9000)]).run()
        self.assertEqual(len(report.kept), 2)
        own = self.own_jobs()
        self.assertEqual(len(own), 2)
        for job in own.values():
            self.assertIn("python3 -m station run toy-", job["command"])
            self.assertFalse(job["mail"])   # DISABLE_AT_MAIL=true
        rows = self.station.query("SELECT * FROM predict_passes WHERE sat_name = 'METEOR-M2 3'")
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["direction"] for row in rows}, {"Southbound"})
        self.assertEqual(len(self.ledger.all_records()), 2)

    def test_rescheduling_replaces_only_own_jobs(self) -> None:
        foreign_before = self.foreign_state()
        self.scheduler([toy_event(3600), toy_event(9000)]).run()
        first_ids = set(self.own_jobs())
        self.scheduler([toy_event(3600), toy_event(9000)]).run()
        second_ids = set(self.own_jobs())
        self.assertEqual(len(second_ids), 2)
        self.assertEqual(first_ids & second_ids, set(), "old own jobs should have been replaced")
        self.assertEqual(self.foreign_state(), foreign_before)
        rows = self.station.query("SELECT at_job_id FROM predict_passes WHERE sat_name = 'METEOR-M2 3'")
        self.assertEqual({str(row["at_job_id"]) for row in rows}, second_ids)

    def test_unschedule_removes_only_own(self) -> None:
        foreign_before = self.foreign_state()
        scheduler = self.scheduler([toy_event(3600)])
        scheduler.run()
        removed = scheduler.remove_own_future_jobs()
        self.assertEqual(removed, 1)
        self.assertEqual(self.own_jobs(), {})
        self.assertEqual(self.foreign_state(), foreign_before)
        self.assertEqual(self.ledger.all_records(), [])

    def test_foreign_row_blocks_overlapping_candidate(self) -> None:
        # overlaps the classic METEOR-M2 4 row at NOW + 20000
        report = self.scheduler([toy_event(19900)]).run()
        self.assertEqual(report.kept, [])
        self.assertIn("scheduled by something else", report.dropped[0][1])
        self.assertEqual(self.own_jobs(), {})

    def test_foreign_row_with_same_start_is_never_overwritten(self) -> None:
        self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, at_job_id) "
                             "VALUES ('HAND MADE', ?, ?, 10, 1, 0)", (NOW + 50000, NOW + 50001))
        event = toy_event(50000)
        event.end_unix = NOW + 50000 + 600
        # the hand-made row ends after one second, so with no gap only the start time collides
        self.context.station.plugins_file.job_gap_seconds = 0
        report = self.scheduler([event]).run()
        rows = self.station.query("SELECT sat_name FROM predict_passes WHERE pass_start = ?", (NOW + 50000,))
        self.assertEqual(rows, [{"sat_name": "HAND MADE"}])
        self.assertEqual(self.own_jobs(), {}, "the at job must be taken back when the row cannot be written")
        self.assertEqual(len(report.failed) + len(report.dropped), 1)

    def test_unknown_job_in_our_queue_is_left_alone(self) -> None:
        stamp = time.strftime("%Y%m%d%H%M", time.localtime(NOW + 40000))
        subprocess.run(["at", "-q", "p", "-t", stamp], input="echo stranger", text=True, capture_output=True,
                       env=self.station.environment(), check=True)
        self.scheduler([toy_event(3600)]).run()
        self.scheduler([toy_event(3600)]).run()
        commands = [job["command"] for job in self.own_jobs().values()]
        self.assertIn("echo stranger", commands)

    def test_started_jobs_are_not_removed(self) -> None:
        self.scheduler([toy_event(3600)]).run()
        record = self.ledger.all_records()[0]
        record.state = STATE_RUNNING
        self.ledger.save(record)
        self.scheduler([]).run()
        self.assertEqual(len(self.own_jobs()), 1)
        self.assertEqual(len(self.ledger.all_records()), 1)

    def test_soon_starting_job_is_left_alone_and_blocks_its_slot(self) -> None:
        self.scheduler([toy_event(30)]).run()
        report = self.scheduler([toy_event(30), toy_event(120, target_name="METEOR-M2 4")]).run()
        self.assertEqual(len(self.own_jobs()), 1)
        self.assertEqual(len(report.dropped), 2)

    def test_dry_run_changes_nothing(self) -> None:
        self.scheduler([toy_event(3600)]).run()
        jobs_before = self.station.at_jobs()
        rows_before = self.station.query("SELECT * FROM predict_passes ORDER BY pass_start")
        report = self.scheduler([toy_event(3600), toy_event(9000)], dry_run=True).run()
        self.assertEqual(len(report.kept), 2, "own replaceable rows must not block a dry run")
        self.assertEqual(self.station.at_jobs(), jobs_before)
        self.assertEqual(self.station.query("SELECT * FROM predict_passes ORDER BY pass_start"), rows_before)


if __name__ == "__main__":
    unittest.main()
