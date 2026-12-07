"""Regression tests from the outside code review of 2026-12-07: scheduling, `at` queue, plan sources.

One test per review finding, named after it (test_p1_..., test_p2_...). Each one failed on the
code before the fix. The findings are about keeping the existing schedule when something goes
wrong, honest `at` queue results, the external plan source and the memory check.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_review_scheduling -v
"""
from __future__ import annotations

import os
import subprocess
import time
import unittest

from station.atqueue import AtQueue
from station.classic import clear_classic_schedule
from station.clashes import resolve_clashes
from station.database import PassDatabase
from station.jobs import STATE_RUNNING, JobLedger, JobRecord
from station.models import Event
from station.plan_sources import EnabledPlugin, ExternalPlanSource, PlanSource
from station.predict import PredictError, passes_between
from station.scheduler import Scheduler
from station.tests.helpers import (TOY_ACQUIRE, TOY_PLUGIN_YAML, FakeToolsOnPath, TestStation,
                                   write_predict_spec)
from station.tle import write_plugin_tle

# a whole-minute "now", so `at` rounding does not blur the tests
NOW = int(time.time()) - (int(time.time()) % 60)

# the toy plugin with its target behind a switch that is off by default
SWITCHED_TOY_YAML = TOY_PLUGIN_YAML.replace(
    '        satellites: ["METEOR-M2 3"]\n',
    '        satellites: ["METEOR-M2 3"]\n        enabled_setting: schedule_m2_3\n',
).rstrip(" ") + """\
      schedule_m2_3:
        type: bool
        default: false
        description: Schedule METEOR-M2 3.
"""


class StaticPlanSource(PlanSource):
    """Hands back a fixed list of events (copied each time, as a real source makes new ones)."""

    name = "static"

    def __init__(self, events: list[Event]) -> None:
        self.template = events

    def events(self, enabled_plugins, window_start, window_end):
        return [Event.from_dict(event.to_dict()) for event in self.template]


def toy_event(start_offset: int, devices: list[str] | None = None, memory_mb: int = 50,
              process_minutes: int = 0, priority: int = 5) -> Event:
    return Event(plugin_name="toy", target_type="satellite_pass", target_name="METEOR-M2 3",
                 start_unix=NOW + start_offset, end_unix=NOW + start_offset + 600, max_elevation=40,
                 start_azimuth=10, azimuth_at_max=100, priority=priority,
                 devices=["sdr"] if devices is None else devices, memory_mb=memory_mb,
                 process_minutes=process_minutes)


class TemporaryEnvironment:
    """Set environment variables for the length of a `with` block (for the fake tools)."""

    def __init__(self, **values: str) -> None:
        self.values = values
        self.saved: dict[str, str | None] = {}

    def __enter__(self) -> "TemporaryEnvironment":
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exception_info: object) -> None:
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ReviewSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.station.add_plugin("toy", TOY_PLUGIN_YAML, {"acquire": TOY_ACQUIRE})
        self.fake_tools = FakeToolsOnPath(self.station)
        self.fake_tools.__enter__()

    def tearDown(self) -> None:
        self.fake_tools.__exit__()
        self.station.cleanup()

    def run_cli(self, *arguments: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", "-m", "station", *arguments], capture_output=True, text=True,
                              env=self.station.environment(extra_env), cwd=str(self.station.home), timeout=120)

    def scheduler(self, events: list[Event]) -> Scheduler:
        context = self.station.context()
        return Scheduler(context, StaticPlanSource(events), AtQueue(), PassDatabase(self.station.db_path),
                         JobLedger(context.station.state_dir), now_unix=NOW)

    def schedule_state(self) -> tuple[dict, list, list]:
        """(own at jobs, job record ids, predict_passes rows) - what must survive a failed run."""
        own_jobs = {job_id: job for job_id, job in self.station.at_jobs().items() if job["queue"] == "p"}
        records = sorted(record.job_id for record in JobLedger(self.station.home / "tmp" / "station").all_records())
        rows = self.station.query("SELECT sat_name, pass_start, at_job_id FROM predict_passes ORDER BY pass_start")
        return own_jobs, records, rows

    # ----- P1 ----------------------------------------------------------------------------------

    def test_p1_bad_plugins_yml_keeps_existing_schedule(self) -> None:
        spec = write_predict_spec(self.station, {"METEOR-M2 3": [
            {"start": NOW + 3600, "duration": 900, "max_elevation": 54, "start_azimuth": 10, "azimuth_at_max": 95}]})
        first = self.run_cli("schedule", extra_env={"FAKE_PREDICT_SPEC": str(spec)})
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = self.schedule_state()
        self.assertEqual(len(before[0]), 1)

        # a setting with the wrong type: the run must stop before removing anything
        self.station.write_plugins_yml("plugins:\n  toy:\n    settings:\n      gain: loud\n")
        second = self.run_cli("schedule", extra_env={"FAKE_PREDICT_SPEC": str(spec)})
        self.assertNotEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.schedule_state(), before, "a bad plugins.yml must leave the old schedule in place")

        # an external plan that cannot be read must not wipe the schedule either
        self.station.write_plugins_yml("plugins:\n  toy:\n    enabled: true\n")
        third = self.run_cli("schedule", "--plan-source", "external", "--plan-file", str(self.station.root / "missing.json"))
        self.assertNotEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertEqual(self.schedule_state(), before, "an unreadable plan must leave the old schedule in place")

        # predict failing: same
        fourth = self.run_cli("schedule", extra_env={"FAKE_PREDICT_SPEC": str(spec), "FAKE_PREDICT_FAIL": "1"})
        self.assertNotEqual(fourth.returncode, 0, fourth.stdout + fourth.stderr)
        self.assertEqual(self.schedule_state(), before, "a failing predict must leave the old schedule in place")

    # ----- P2 ----------------------------------------------------------------------------------

    def test_p2_failed_atrm_or_atq_keeps_records_and_rows(self) -> None:
        self.scheduler([toy_event(3600)]).run()
        before = self.schedule_state()
        self.assertEqual(len(before[0]), 1)

        for failing_tool in ("FAKE_ATRM_FAIL", "FAKE_ATQ_FAIL"):
            with self.subTest(failing_tool=failing_tool), TemporaryEnvironment(**{failing_tool: "1"}):
                self.scheduler([toy_event(3600)]).run()
                own_jobs, records, rows = self.schedule_state()
                self.assertEqual(own_jobs, before[0], "the at job that could not be removed must be the only one")
                self.assertEqual(records, before[1], "its job record must stay so the at job can still run")
                self.assertEqual(rows, before[2], "its predict_passes row must stay")

    # ----- P7 ----------------------------------------------------------------------------------

    def test_p7_external_plan_honours_target_switch(self) -> None:
        self.station.add_plugin("switched", SWITCHED_TOY_YAML.replace("name: toy", "name: switched"),
                                {"acquire": TOY_ACQUIRE})
        self.station.write_plugins_yml("plugins:\n  toy:\n    enabled: false\n")
        (self.station.home / "tmp" / "switched.tle").write_text(
            "\n".join((self.station.home / "tmp" / "weather.txt").read_text().splitlines()[:3]) + "\n")
        context = self.station.context()
        plugin = context.plugin_named("switched")
        enabled = [EnabledPlugin(plugin, context.settings_for(plugin))]
        self.assertFalse(enabled[0].settings["schedule_m2_3"])
        entries = [
            {"norad": 57166, "name": "METEOR-M2 3", "start_unix": NOW + 600, "end_unix": NOW + 1500},
            {"norad": 57166, "name": "Meteor M2-3 by number only", "start_unix": NOW + 9000, "end_unix": NOW + 9900},
        ]
        source = ExternalPlanSource(context.station, context.log, entries=entries)
        self.assertEqual(source.events(enabled, NOW, NOW + 86400), [],
                         "a target switched off by its setting must not be scheduled from an external plan")

    # ----- P8 ----------------------------------------------------------------------------------

    def test_p8_malformed_external_entry_is_skipped_not_fatal(self) -> None:
        context = self.station.context()
        plugin = context.plugin_named("toy")
        enabled = [EnabledPlugin(plugin, context.settings_for(plugin))]
        entries = [
            {"name": "METEOR-M2 3", "start_unix": "bad", "end_unix": NOW + 1500},
            {"name": "METEOR-M2 3", "start_unix": None, "end_unix": NOW + 1500},
            {"name": "METEOR-M2 3", "start_unix": NOW + 3000, "end_unix": NOW + 3900, "max_elevation": "high"},
            {"name": "unknown name", "norad": "not a number", "start_unix": NOW + 5000, "end_unix": NOW + 5900},
            {"name": "METEOR-M2 3", "start_unix": NOW + 9000, "end_unix": NOW + 9900, "max_elevation": 33},
        ]
        source = ExternalPlanSource(context.station, context.log, entries=entries)
        events = source.events(enabled, NOW, NOW + 86400)
        self.assertEqual([(event.start_unix, event.max_elevation) for event in events], [(NOW + 9000, 33)])
        log_text = self.station.log_file.read_text()
        self.assertIn("external plan entry 0", log_text)
        self.assertIn("skipped", log_text)

    # ----- P17 ---------------------------------------------------------------------------------

    def test_p17_memory_counts_queued_jobs_and_only_concurrent_use(self) -> None:
        # a: our own job already running, 250 MB, still decoding for 10 minutes after its pass
        self.station.write_plugins_yml("memory_budget_mb: 300\nplugins:\n  toy:\n    enabled: true\n")
        running = toy_event(-60, memory_mb=250, process_minutes=10)
        context = self.station.context()
        ledger = JobLedger(context.station.state_dir)
        ledger.save(JobRecord(job_id=running.job_id, plugin_name="toy", event=running.to_dict(),
                              at_job_id=0, state=STATE_RUNNING))
        # a camera job right after the pass, while the running job is still decoding: 250 + 100 > 300
        candidate = toy_event(600, devices=["camera"], memory_mb=100)
        report = self.scheduler([candidate]).run()
        self.assertEqual(report.kept, [], "a running job's memory must count against new jobs")
        self.assertIn("300 MB budget", report.dropped[0][1])

        # b: two 200 MB jobs one after the other never run together, so a 100 MB job across both fits
        first = toy_event(0, devices=["camera1"], memory_mb=200, priority=9)
        second = toy_event(1200, devices=["camera2"], memory_mb=200, priority=9)
        long_one = Event.from_dict({**toy_event(0, devices=["camera3"], memory_mb=100).to_dict(),
                                    "end_unix": NOW + 1800})
        kept, dropped = resolve_clashes([first, second, long_one], [], 300, 0)
        self.assertEqual(dropped, [], "only memory used at the same moment may be added up")
        self.assertEqual(len(kept), 3)

    # ----- P20 ---------------------------------------------------------------------------------

    def test_p20_classic_rows_stay_when_atrm_fails(self) -> None:
        stamp = time.strftime("%Y%m%d%H%M", time.localtime(NOW + 7200))
        subprocess.run(["at", "-q", "a", "-t", stamp], input="/home/x/raspberry-noaa-v2/scripts/receive_meteor.sh",
                       text=True, capture_output=True, env=self.station.environment(), check=True)
        classic_job_id = int(next(iter(self.station.at_jobs())))
        self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, at_job_id) "
                             "VALUES ('METEOR-M2 4', ?, ?, 50, 1, ?)", (NOW + 7200, NOW + 8100, classic_job_id))
        context = self.station.context()
        with TemporaryEnvironment(FAKE_ATRM_FAIL="1"):
            clear_classic_schedule(PassDatabase(self.station.db_path), context.log, dry_run=False)
        self.assertEqual(len(self.station.at_jobs()), 1, "the classic job is still queued")
        self.assertEqual(len(self.station.query("SELECT * FROM predict_passes WHERE at_job_id = ?", (classic_job_id,))), 1,
                         "its row must stay while the job is still queued")

    # ----- P23 (PLAUSIBLE) ---------------------------------------------------------------------

    def test_p23_failing_predict_and_tle_rewrite(self) -> None:
        context = self.station.context()
        plugin = context.plugin_named("toy")
        tle_path = write_plugin_tle(plugin, context.station.tmp_dir, context.station.tmp_dir, context.log)
        old_inode = tle_path.stat().st_ino
        with open(tle_path, encoding="latin-1") as reader_of_the_old_file:
            write_plugin_tle(plugin, context.station.tmp_dir, context.station.tmp_dir, context.log)
            # a reader that opened the file before the rewrite still sees a whole file
            self.assertIn("METEOR-M2 3", reader_of_the_old_file.read())
        self.assertNotEqual(tle_path.stat().st_ino, old_inode,
                            "the TLE file must be replaced in one step, not rewritten in place")

        spec = write_predict_spec(self.station, {"METEOR-M2 3": []})
        with TemporaryEnvironment(FAKE_PREDICT_FAIL="1", FAKE_PREDICT_SPEC=str(spec)):
            with self.assertRaises(PredictError, msg="a failing predict must not look like 'no passes'"):
                list(passes_between(tle_path, "METEOR-M2 3", NOW, NOW + 86400))

    # ----- P27 (PLAUSIBLE) ---------------------------------------------------------------------

    def test_p27_job_record_exists_before_at_job_is_queued(self) -> None:
        context = self.station.context()
        ledger = JobLedger(context.station.state_dir)
        records_seen_at_submit = []

        class RecordCheckingQueue(AtQueue):
            """An at queue that notes whether the job's record already existed when queued."""

            def submit(self, command: str, run_at_unix: int, send_mail: bool):
                job_id = command.split()[-1]
                records_seen_at_submit.append(ledger.load(job_id) is not None)
                return super().submit(command, run_at_unix, send_mail)

        Scheduler(context, StaticPlanSource([toy_event(3600)]), RecordCheckingQueue(),
                  PassDatabase(self.station.db_path), ledger, now_unix=NOW).run()
        self.assertEqual(records_seen_at_submit, [True],
                         "a job `at` starts at once must already find its record")
        self.assertEqual(ledger.all_records()[0].at_job_id, int(next(iter(self.station.at_jobs()))))


if __name__ == "__main__":
    unittest.main()
