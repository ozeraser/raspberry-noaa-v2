"""Tests: the scheduler_engine switch in scripts/schedule.sh, and the settings that carry it.

schedule.sh is run for real in a pretend home folder (HOME and ~/.noaa-v2.conf point into the
test station) with the fake at/predict tools on PATH.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_switch -v
"""
from __future__ import annotations

import json
import subprocess
import time
import unittest

import yaml

from station.tests.helpers import REPO_DIR, TestStation, write_predict_spec

NOW = int(time.time())


class SchedulerEngineSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation(link_repo_plugins=True, extra_conf={"METEOR_M2_3_SCHEDULE": "true"})
        scripts = self.station.home / "scripts"
        (scripts / "common.sh").symlink_to(REPO_DIR / "scripts" / "common.sh")
        (scripts / "schedule.sh").symlink_to(REPO_DIR / "scripts" / "schedule.sh")
        (self.station.home / "tmp" / "orbit.tle").write_text("")
        self.spec = write_predict_spec(self.station, {"METEOR-M2 3": [
            {"start": NOW + 3600, "duration": 900, "max_elevation": 50, "start_azimuth": 10, "azimuth_at_max": 95}]})

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_schedule_sh(self, engine: str) -> subprocess.CompletedProcess:
        conf_text = self.station.conf_path.read_text() + f"SCHEDULER_ENGINE={engine}\n"
        (self.station.root / ".noaa-v2.conf").write_text(conf_text)
        environment = self.station.environment({"HOME": str(self.station.root), "USER": "tester",
                                                "FAKE_PREDICT_SPEC": str(self.spec)})
        environment.pop("STATION_CONF")   # the core must find ~/.noaa-v2.conf by itself, as on a station
        return subprocess.run(["bash", str(self.station.home / "scripts" / "schedule.sh")], capture_output=True,
                              text=True, env=environment, cwd=str(self.station.root), timeout=300)

    def test_plugins_engine_hands_over_to_the_core(self) -> None:
        completed = self.run_schedule_sh("plugins")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("handing over to the plugin scheduler", completed.stdout)
        queues = [job["queue"] for job in self.station.at_jobs().values()]
        self.assertEqual(queues, ["p"])
        self.assertEqual(len(self.station.query("SELECT * FROM predict_passes")), 1)

    def test_classic_engine_does_not_use_the_core(self) -> None:
        completed = self.run_schedule_sh("classic")
        self.assertNotIn("handing over", completed.stdout + self.station.log_file.read_text())
        self.assertNotIn("p", [job["queue"] for job in self.station.at_jobs().values()])



class ClearClassicTests(unittest.TestCase):
    """`python3 -m station clear-classic` removes only queued receive_meteor.sh jobs and their rows."""

    def setUp(self) -> None:
        self.station = TestStation()
        environment = self.station.environment()
        commands = (("a", "/home/x/raspberry-noaa-v2/scripts/receive_meteor.sh \"METEOR-M2 3\" ..."),
                    ("a", "echo something else"),
                    ("i", "/home/x/raspberry-noaa-v2/scripts/receive_meteor.sh in another queue"))
        for queue, command in commands:
            stamp = time.strftime("%Y%m%d%H%M", time.localtime(NOW + 7200))
            subprocess.run(["at", "-q", queue, "-t", stamp], input=command, text=True, capture_output=True,
                           env=environment, check=True)
        for job_id, start in ((1, NOW + 7200), (2, NOW + 9000), (3, NOW + 11000)):
            self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, "
                                 "at_job_id) VALUES ('X', ?, ?, 40, 1, ?)", (start, start + 600, job_id))

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_clear(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", "-m", "station", "clear-classic", *extra], capture_output=True, text=True,
                              env=self.station.environment(), cwd=str(self.station.home), timeout=120)

    def test_dry_run_changes_nothing(self) -> None:
        completed = self.run_clear("--dry-run")
        self.assertIn("Would remove classic at job 1", completed.stdout)
        self.assertEqual(len(self.station.at_jobs()), 3)

    def test_only_classic_meteor_jobs_go(self) -> None:
        self.run_clear()
        self.assertEqual(sorted(self.station.at_jobs()), ["2", "3"])
        remaining = [row["at_job_id"] for row in self.station.query("SELECT at_job_id FROM predict_passes")]
        self.assertEqual(sorted(remaining), [2, 3])

class SettingsTests(unittest.TestCase):
    def test_settings_default_to_classic(self) -> None:
        settings = yaml.safe_load((REPO_DIR / "config" / "settings.yml").read_text())
        self.assertEqual(settings["scheduler_engine"], "classic")
        schema = json.loads((REPO_DIR / "config" / "settings_schema.json").read_text())
        self.assertEqual(schema["properties"]["scheduler_engine"]["enum"], ["classic", "plugins"])
        self.assertNotIn("scheduler_engine", schema["required"], "older settings.yml files must stay valid")

    def test_template_writes_the_setting_with_a_default(self) -> None:
        template = (REPO_DIR / "ansible" / "roles" / "common" / "templates" / "noaa-v2.conf.j2").read_text()
        self.assertIn("SCHEDULER_ENGINE={{ scheduler_engine | default('classic') }}", template)
        self.assertIn("AUDIO_OUTPUT={{ audio_output }}", template)

    def test_example_plugins_file_is_valid(self) -> None:
        from station.config import load_plugins_file
        plugins_file = load_plugins_file(REPO_DIR / "config" / "plugins.example.yml")
        self.assertEqual(set(plugins_file.plugins), {"meteor-lrpt", "iss"})


if __name__ == "__main__":
    unittest.main()
