"""Tests: `python3 -m station schedule` (dry run and live) with a fake `predict` on PATH,
the sun-elevation filter, and the external plan source.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_schedule_cli -v
"""
from __future__ import annotations

import json
import subprocess
import time
import unittest

from station.plan_sources import EnabledPlugin, ExternalPlanSource
from station.tests.helpers import TOY_ACQUIRE, TOY_PLUGIN_YAML, TestStation, write_predict_spec

NOW = int(time.time())
SUN_SETTING = """\
      schedule_sun_min_elevation:
        type: int
        default: -6
        description: Do not schedule passes that start with the sun lower than this.
"""


class ScheduleCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.station.add_plugin("toy", TOY_PLUGIN_YAML.rstrip(" ") + SUN_SETTING, {"acquire": TOY_ACQUIRE})
        # high pass in an hour, a low one at +3 h, a night-time one at +5 h, one already under way
        self.passes = {"METEOR-M2 3": [
            {"start": NOW - 120, "duration": 600, "max_elevation": 60, "start_azimuth": 10, "azimuth_at_max": 90},
            {"start": NOW + 3600, "duration": 900, "max_elevation": 54, "start_azimuth": 10, "azimuth_at_max": 95},
            {"start": NOW + 3 * 3600, "duration": 600, "max_elevation": 12, "start_azimuth": 200, "azimuth_at_max": 260},
            {"start": NOW + 5 * 3600, "duration": 900, "max_elevation": 70, "start_azimuth": 200, "azimuth_at_max": 260},
        ]}
        self.spec_path = write_predict_spec(self.station, self.passes)

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_cli(self, *arguments: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        environment = self.station.environment({"FAKE_PREDICT_SPEC": str(self.spec_path),
                                                "FAKE_SUN_NIGHT_FROM": str(NOW + 4 * 3600), **(extra_env or {})})
        return subprocess.run(["python3", "-m", "station", *arguments], capture_output=True, text=True,
                              env=environment, cwd=str(self.station.home), timeout=120)

    def test_dry_run_shows_the_plan_and_changes_nothing(self) -> None:
        completed = self.run_cli("schedule", "--dry-run")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        output = completed.stdout
        self.assertIn("dry run", output)
        self.assertEqual(output.count("Would schedule toy METEOR-M2 3"), 1, output)
        self.assertIn("54 deg", output)
        self.assertIn("sun elevation -30 is below schedule_sun_min_elevation -6", output)
        self.assertEqual(self.station.at_jobs(), {})
        self.assertEqual(self.station.query("SELECT * FROM predict_passes"), [])
        self.assertFalse((self.station.home / "tmp" / "toy.tle").exists(), "dry run must not write tmp/toy.tle")
        calls = self.station.tool_calls("predict")
        self.assertTrue(calls)
        # predict is given a short relative TLE name and run from the folder that holds it
        self.assertEqual(calls[0]["args"][:4], ["-t", "toy.tle", "-p", "METEOR-M2 3"])

    def test_live_schedule_queues_jobs_and_rows(self) -> None:
        completed = self.run_cli("schedule")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        jobs = self.station.at_jobs()
        self.assertEqual(len(jobs), 1)
        job = next(iter(jobs.values()))
        self.assertEqual(job["queue"], "p")
        self.assertIn(f"cd {self.station.home} && python3 -m station run toy-", job["command"])
        rows = self.station.query("SELECT sat_name, max_elev, pass_start_azimuth, azimuth_at_max, direction FROM predict_passes")
        self.assertEqual(rows, [{"sat_name": "METEOR-M2 3", "max_elev": 54, "pass_start_azimuth": 10,
                                 "azimuth_at_max": 95, "direction": "Southbound"}])
        tle_text = (self.station.home / "tmp" / "toy.tle").read_text()
        self.assertIn("METEOR-M2 3", tle_text)
        self.assertNotIn("METEOR-M2 4", tle_text)
        listing = self.run_cli("jobs").stdout
        self.assertIn("scheduled", listing)

    def test_disabled_plugin_schedules_nothing(self) -> None:
        self.station.write_plugins_yml("plugins:\n  toy:\n    enabled: false\n")
        completed = self.run_cli("schedule", "--dry-run")
        self.assertIn("No plugins are enabled", completed.stdout)

    def test_validate_and_list_plugins(self) -> None:
        completed = self.run_cli("validate")
        self.assertEqual(completed.returncode, 0, completed.stdout)
        self.assertIn("OK    toy", completed.stdout)
        listing = json.loads(self.run_cli("list-plugins", "--json").stdout)
        self.assertEqual(listing[0]["name"], "toy")
        gain = next(setting for setting in listing[0]["settings"] if setting["name"] == "gain")
        self.assertEqual((gain["type"], gain["default"], gain["min"], gain["max"]), ("float", 10.5, 0, 50))

    def test_validate_reports_broken_plugin(self) -> None:
        self.station.add_plugin("broken", "name: broken\ndescription: x\n", {"acquire": TOY_ACQUIRE})
        completed = self.run_cli("validate")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("broken/plugin.yaml: field 'targets'", completed.stdout)


class ExternalPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.station.add_plugin("toy", TOY_PLUGIN_YAML, {"acquire": TOY_ACQUIRE})
        # the plugin's own TLE file, as a local schedule would have written it
        (self.station.home / "tmp" / "toy.tle").write_text(
            "\n".join((self.station.home / "tmp" / "weather.txt").read_text().splitlines()[:3]) + "\n")
        self.context = self.station.context()
        plugin = self.context.plugin_named("toy")
        self.enabled = [EnabledPlugin(plugin, self.context.settings_for(plugin))]

    def tearDown(self) -> None:
        self.station.cleanup()

    def test_entries_become_events(self) -> None:
        entries = [
            {"norad": 57166, "name": "METEOR-M2 3", "start_unix": NOW + 600, "end_unix": NOW + 1500,
             "max_elevation": 41, "record": True},
            {"norad": 57166, "name": "Meteor M2-3 (as Home Assistant calls it)", "start_unix": NOW + 9000,
             "end_unix": NOW + 9900, "max_elevation": 33, "record": True},
            {"norad": 57166, "name": "METEOR-M2 3", "start_unix": NOW + 20000, "end_unix": NOW + 20900,
             "max_elevation": 70, "record": False},
            {"norad": 99999, "name": "UNKNOWN", "start_unix": NOW + 30000, "end_unix": NOW + 30900,
             "max_elevation": 70, "record": True},
            {"name": "broken entry"},
        ]
        source = ExternalPlanSource(self.context.station, self.context.log, entries=entries)
        events = source.events(self.enabled, NOW, NOW + 86400)
        self.assertEqual([(event.target_name, event.max_elevation) for event in events],
                         [("METEOR-M2 3", 41), ("METEOR-M2 3", 33)])
        self.assertEqual(events[0].source, "external")
        self.assertTrue(events[0].tle_file.endswith("toy.tle"))

    def test_dry_run_with_plan_file(self) -> None:
        plan_path = self.station.root / "plan.json"
        plan_path.write_text(json.dumps([{"norad": 57166, "name": "METEOR-M2 3", "start_unix": NOW + 600,
                                          "end_unix": NOW + 1500, "max_elevation": 41, "record": True}]))
        completed = subprocess.run(["python3", "-m", "station", "schedule", "--dry-run", "--plan-source", "external",
                                    "--plan-file", str(plan_path)], capture_output=True, text=True,
                                   env=self.station.environment(), cwd=str(self.station.home), timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("plan source 'external'", completed.stdout)
        self.assertIn("Would schedule toy METEOR-M2 3", completed.stdout)


if __name__ == "__main__":
    unittest.main()
