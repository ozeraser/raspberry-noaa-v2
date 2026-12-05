"""Tests: the job runner with a small toy plugin (bash steps that record their environment).

Checks the step order, the environment variables, saving raw data to the SD-card folder,
filing the result, device locks, failures and time limits.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_runner -v
"""
from __future__ import annotations

import os
import subprocess
import time
import unittest

from station.database import PassDatabase
from station.jobs import STATE_FAILED, STATE_FINISHED, JobLedger, JobRecord
from station.models import Event
from station.resources import DeviceLocks
from station.runner import JobRunner
from station.tests.helpers import (TOY_ACQUIRE, TOY_PLUGIN_YAML, TOY_PROCESS, FakeToolsOnPath, TestStation,
                                   read_env_dump)

FAILING_ACQUIRE = """\
    #!/bin/bash
    # Toy acquire that fails, for tests.
    set -u
    echo "receiver not found"
    python3 -m station.result_file --failure --message "receiver not found"
    """

EXPECTED_VARIABLES = (
    "PLUGIN_NAME", "PLUGIN_DIR", "JOB_ID", "JOB_DIR", "STEP", "RESULT_FILE", "TARGET_TYPE", "TARGET_NAME",
    "NORAD_ID", "TLE_FILE", "PASS_START_UNIX", "PASS_END_UNIX", "PASS_DURATION_SECONDS", "MAX_ELEVATION",
    "START_AZIMUTH", "AZIMUTH_AT_MAX", "DIRECTION", "PASS_SIDE", "FILE_BASE", "WORK_DIR", "WORK_DIR_IN_RAM",
    "RAW_DATA_DIR", "OUTPUT_DIR", "THUMB_DIR", "STATION_HOME", "STATION_CONFIG", "STATION_DB_FILE",
    "STATION_LATITUDE", "STATION_LONGITUDE", "STATION_ALTITUDE", "LOG_FILE", "LOG_LEVEL", "SETTING_GAIN",
    "SETTING_MIN_ELEVATION", "SETTING_DELETE_RAW_DATA", "SETTING_RAW_KEEP_DAYS", "SETTING_RAW_MAX_MB",
)


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.fake_tools = FakeToolsOnPath(self.station)
        self.fake_tools.__enter__()
        self.now = int(time.time())

    def tearDown(self) -> None:
        self.fake_tools.__exit__()
        self.station.cleanup()

    def prepare_job(self, acquire: str = TOY_ACQUIRE, process: str | None = TOY_PROCESS,
                    end_offset: int = 30) -> tuple[JobRunner, JobRecord]:
        steps = {"acquire": acquire}
        if process is not None:
            steps["process"] = process
        self.station.add_plugin("toy", TOY_PLUGIN_YAML, steps)
        context = self.station.context()
        event = Event(plugin_name="toy", target_type="satellite_pass", target_name="METEOR-M2 3",
                      start_unix=self.now - 10, end_unix=self.now + end_offset, max_elevation=44,
                      start_azimuth=200, azimuth_at_max=250, norad_id=57166, tle_file="/nowhere/toy.tle",
                      priority=5, devices=["sdr"], memory_mb=50)
        ledger = JobLedger(context.station.state_dir)
        record = JobRecord(job_id=event.job_id, plugin_name="toy", event=event.to_dict(), at_job_id=3)
        ledger.save(record)
        database = PassDatabase(self.station.db_path)
        database.insert_predicted_pass(event, 3)
        runner = JobRunner(context, ledger, database, sleep=lambda seconds: None, clock=lambda: float(self.now))
        runner.device_wait_seconds = 0
        return runner, record

    def test_full_job_runs_steps_and_files_the_result(self) -> None:
        runner, record = self.prepare_job()
        self.assertEqual(runner.run(record.job_id), 0)
        job_dir = runner.ledger.job_dir(record.job_id)
        acquire_env = read_env_dump(job_dir / "acquire.env")
        for name in EXPECTED_VARIABLES:
            self.assertIn(name, acquire_env, f"{name} missing from the acquire environment")
        self.assertEqual(acquire_env["ACQUIRE_SECONDS"], "30")
        self.assertEqual(acquire_env["DIRECTION"], "Northbound")
        self.assertEqual(acquire_env["PASS_SIDE"], "W")
        self.assertEqual(acquire_env["STATION_LATITUDE"], "10.5")
        self.assertEqual(acquire_env["SETTING_GAIN"], "10.5")
        self.assertEqual(acquire_env["RAW_DATA_DIR"], str(self.station.audio / "toy"))
        self.assertEqual(acquire_env["STEP"], "acquire")

        process_env = read_env_dump(job_dir / "process.env")
        self.assertEqual(process_env["STEP"], "process")
        self.assertTrue(process_env["RAW_FILES"].endswith(".raw"))
        self.assertTrue(process_env["ACQUIRE_RESULT_FILE"].endswith("acquire.json"))

        file_base = acquire_env["FILE_BASE"]
        self.assertTrue((self.station.audio / "toy" / f"{file_base}.raw").exists(), "raw data saved to SD card")
        self.assertTrue((self.station.images / f"{file_base}-toy.jpg").exists())
        self.assertFalse(os.path.exists(acquire_env["WORK_DIR"]), "work folder removed afterwards")

        rows = self.station.query("SELECT * FROM decoded_passes")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["file_path"], rows[0]["daylight_pass"], rows[0]["gain"]), (file_base, 1, 10.5))
        self.assertEqual(self.station.query("SELECT is_active FROM predict_passes"), [{"is_active": 0}])
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FINISHED)
        self.assertEqual(set(saved.steps), {"acquire", "process"})
        log_text = self.station.log_file.read_text()
        self.assertIn("running acquire", log_text)
        self.assertIn("filed capture", log_text)

    def test_finished_job_is_not_run_again(self) -> None:
        runner, record = self.prepare_job()
        self.assertEqual(runner.run(record.job_id), 0)
        self.assertEqual(runner.run(record.job_id), 1)
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FINISHED)
        self.assertEqual(saved.message, "toy picture")

    def test_delete_raw_data_setting_skips_the_copy(self) -> None:
        self.station.write_plugins_yml("plugins:\n  toy:\n    settings:\n      delete_raw_data: true\n")
        runner, record = self.prepare_job()
        self.assertEqual(runner.run(record.job_id), 0)
        self.assertFalse((self.station.audio / "toy").exists() and any((self.station.audio / "toy").iterdir()))

    def test_failed_acquire_stops_the_job(self) -> None:
        runner, record = self.prepare_job(acquire=FAILING_ACQUIRE)
        self.assertEqual(runner.run(record.job_id), 1)
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FAILED)
        self.assertIn("receiver not found", saved.message)
        self.assertNotIn("process", saved.steps)
        self.assertEqual(self.station.query("SELECT * FROM decoded_passes"), [])
        self.assertIn("acquire output: receiver not found", self.station.log_file.read_text())

    def test_too_late_job_does_not_run(self) -> None:
        runner, record = self.prepare_job(end_offset=-60)
        self.assertEqual(runner.run(record.job_id), 1)
        self.assertIn("too late", runner.ledger.load(record.job_id).message)
        self.assertFalse((runner.ledger.job_dir(record.job_id) / "acquire.env").exists())

    def test_busy_device_fails_the_job(self) -> None:
        runner, record = self.prepare_job()
        with DeviceLocks(runner.station.state_dir, ["sdr"], "someone-else", wait_seconds=0) as locks:
            self.assertTrue(locks.acquired)
            self.assertEqual(runner.run(record.job_id), 1)
        self.assertIn("sdr is busy (someone-else", runner.ledger.load(record.job_id).message)

    def test_disabled_plugin_does_not_run(self) -> None:
        self.station.write_plugins_yml("plugins:\n  toy:\n    enabled: false\n")
        runner, record = self.prepare_job()
        self.assertEqual(runner.run(record.job_id), 1)
        self.assertIn("disabled", runner.ledger.load(record.job_id).message)

    def test_time_limit_stops_the_program(self) -> None:
        runner, _ = self.prepare_job()
        output_path = self.station.root / "sleep.log"
        environment = dict(os.environ, WORK_DIR=str(self.station.root))
        started = time.time()
        exit_code, timed_out = runner.start_and_wait(["sleep", "30"], environment, output_path, 1)
        self.assertTrue(timed_out)
        self.assertLess(time.time() - started, 15)

    def test_run_from_the_command_line(self) -> None:
        runner, record = self.prepare_job(end_offset=120)
        completed = subprocess.run(["python3", "-m", "station", "run", record.job_id], capture_output=True,
                                   text=True, env=self.station.environment(), cwd=str(self.station.home),
                                   timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("finished", completed.stdout)


if __name__ == "__main__":
    unittest.main()
