"""Regression tests from the outside code review of 2026-12-07: plugin scripts, plugin loading and
the twin replay script.

One test per review finding, named after it (test_p11_..., test_p25_...). Each one failed on
the code before the fix. The plugins run with the fake SatDump, MeteorDemod, curl and image
scripts from station/tests/fake_tools and fake_station.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_review_plugins -v
"""
from __future__ import annotations

import json
import subprocess
import time
import unittest

from station.plugin import PluginError, load_plugin
from station.tests.helpers import (FAKE_STATION_DIR, REPO_DIR, TOY_ACQUIRE, TOY_PLUGIN_YAML, TestStation)

# the classic settings the meteor plugin reads (as in test_meteor_plugin.py)
CLASSIC_SETTINGS = {
    "METEOR_M2_3_SCHEDULE": "true", "METEOR_M2_4_SCHEDULE": "true", "METEOR_M2_3_GAIN": "29.7",
    "METEOR_M2_3_SAT_MIN_ELEV": "30", "METEOR_M2_3_SCHEDULE_SUN_MIN_ELEV": "-6",
    "METEOR_M2_3_SUN_MIN_ELEV": "6", "METEOR_M2_3_ENABLE_BIAS_TEE": "", "METEOR_M2_3_FREQ_OFFSET": "0",
    "METEOR_M2_3_SDR_DEVICE_ID": "0", "USE_DEVICE_STRING": "false", "RECEIVER_TYPE": "rtlsdr",
    "METEOR_DECODER": "meteordemod", "FLIP_METEOR_IMG": "true", "METEOR_IMAGE_QUALITY": "90",
    "PRODUCE_POLAR_AZ_EL": "false", "PRODUCE_POLAR_DIRECTION": "false", "DELETE_METEOR_AUDIO": "false",
    "METEOR_RECORDINGS_KEEP_DAYS": "14", "METEOR_RECORDINGS_MAX_MB": "500",
    "CONTRIBUTE_TO_COMMUNITY_COMPOSITES": "false",
}
ISS_DEMOD = str(FAKE_STATION_DIR / "fake_iss_demod.py")


class ReviewPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation(link_repo_plugins=True, extra_conf=CLASSIC_SETTINGS)
        self.station.write_plugins_yml("plugins:\n  iss:\n    enabled: true\n")

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_now(self, plugin: str, *arguments: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", "-m", "station", "run-now", plugin, "--seconds", "60", *arguments],
                              capture_output=True, text=True, env=self.station.environment(extra_env),
                              cwd=str(self.station.home), timeout=300)

    def job_records(self, plugin: str) -> list[dict]:
        jobs_dir = self.station.home / "tmp" / "station" / "jobs"
        return [json.loads(path.read_text()) for path in sorted(jobs_dir.glob(f"{plugin}-*.json"))]

    # ----- P11 ---------------------------------------------------------------------------------

    def test_p11_recorder_error_exit_is_flagged_partial(self) -> None:
        for plugin, extra in (("meteor-lrpt", {}), ("iss", {"ISS_DEMOD_SCRIPT": ISS_DEMOD})):
            with self.subTest(plugin=plugin):
                # SatDump writes part of the pass, then exits with 1 (receiver dropped off USB)
                completed = self.run_now(plugin, extra_env={"FAKE_SATDUMP_EXIT": "1", **extra})
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                record = self.job_records(plugin)[-1]
                self.assertTrue(record["steps"]["acquire"].get("partial"), "acquire must flag the recording partial")
                self.assertIn("exited with code 1", record["steps"]["acquire"]["message"])
                self.assertIn("partial recording", record["message"], "the job record must say so too")

    # ----- P14 ---------------------------------------------------------------------------------

    def test_p14_community_upload_has_time_limit(self) -> None:
        self.station.write_conf({**CLASSIC_SETTINGS, "CONTRIBUTE_TO_COMMUNITY_COMPOSITES": "true"})
        # curl's own "operation timed out" code: the upload failing must not fail the pass
        completed = self.run_now("meteor-lrpt", extra_env={"FAKE_CURL_EXIT": "28"})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        curl_arguments = self.station.tool_calls("curl")[0]["args"]
        self.assertIn("--max-time", curl_arguments, "a stalled upload must not use up the process time limit")
        self.assertIn("--fail", curl_arguments)
        self.assertIn("upload for the community composites failed", self.station.log_file.read_text())

    # ----- P15 ---------------------------------------------------------------------------------

    def test_p15_failed_annotation_keeps_the_picture(self) -> None:
        completed = self.run_now("meteor-lrpt", extra_env={"FAKE_ANNOTATE_FAIL": "1"})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        pictures = sorted(path.name for path in self.station.images.glob("METEOR-M2-3-*.jpg"))
        self.assertEqual(len(pictures), 3, f"pictures must be kept without annotation, got {pictures}")
        self.assertIn("keeping the picture without annotation", self.station.log_file.read_text())

    # ----- P16 ---------------------------------------------------------------------------------

    def test_p16_iss_safety_timeout_also_kills(self) -> None:
        # a stand-in `timeout` that notes its options and then runs the real one
        wrapper_dir = self.station.root / "timeout-wrapper"
        wrapper_dir.mkdir()
        real_timeout = subprocess.run(["bash", "-c", "command -v timeout"], capture_output=True, text=True).stdout.strip()
        calls_file = self.station.root / "timeout-calls.txt"
        (wrapper_dir / "timeout").write_text(f'#!/bin/bash\necho "$@" >> {calls_file}\nexec {real_timeout} "$@"\n')
        (wrapper_dir / "timeout").chmod(0o755)
        environment_path = f"{wrapper_dir}:{self.station.environment()['PATH']}"
        completed = self.run_now("iss", extra_env={"ISS_DEMOD_SCRIPT": ISS_DEMOD, "PATH": environment_path})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        options = calls_file.read_text().split()
        self.assertIn("-k", options, "a satdump that ignores SIGINT must still be killed by the safety net")

    # ----- P24 (PLAUSIBLE) ---------------------------------------------------------------------

    def test_p24_kept_iss_recordings_do_not_overwrite_each_other(self) -> None:
        self.station.write_plugins_yml("plugins:\n  iss:\n    enabled: true\n    settings:\n      delete_raw_data: false\n")
        for _ in range(2):
            completed = self.run_now("iss", extra_env={"ISS_DEMOD_SCRIPT": ISS_DEMOD})
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            time.sleep(1.1)   # job ids (and file names) are per second
        kept = sorted(path.name for path in (self.station.audio / "iss").glob("*.cs8"))
        self.assertEqual(len(kept), 2, f"each pass must keep its own recording, got {kept}")

    # ----- P25 ---------------------------------------------------------------------------------

    def test_p25_replay_refuses_while_a_job_runs(self) -> None:
        script = REPO_DIR / "tests" / "twin" / "replay_meteor_pass.sh"
        recording = self.station.root / "recording.cu8"
        recording.write_bytes(bytes(4096))
        running_dir = self.station.home / "tmp" / "station" / "running"
        running_dir.mkdir(parents=True)
        busy_job = subprocess.Popen(["sleep", "60"])
        try:
            # a job that has already started is no longer in the at queue, so atq is empty
            (running_dir / "meteor-lrpt-20261207-010203.json").write_text(
                json.dumps({"job_id": "meteor-lrpt-20261207-010203", "memory_mb": 150, "pid": busy_job.pid}))
            completed = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60,
                                       env=self.station.environment({
                                           "STATION_HOME": str(self.station.home), "REPLAY_RECORDING": str(recording),
                                           "REPLAY_OUT_DIR": str(self.station.root / "replay-out")}))
        finally:
            busy_job.kill()
            busy_job.wait()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertIn("a station job is running", completed.stderr)
        self.assertEqual(list(self.station.root.glob("replay-slice*")), [], "no slice is cut when refusing")
        script_text = script.read_text()
        self.assertNotIn('/replay-slice.cu8"', script_text, "the slice must get a unique name")
        self.assertIn('if ! python3 "$tools" run-stage slice', script_text, "a failing dd must stop the run")
        self.assertIn("pipe_status[1]", script_text, "a failing tee must stop the run")

    # ----- P26 ---------------------------------------------------------------------------------

    def test_p26_folder_named_like_a_step_is_rejected(self) -> None:
        station = TestStation()
        try:
            folder = station.add_plugin("toy", TOY_PLUGIN_YAML, {"acquire": TOY_ACQUIRE})
            (folder / "process").mkdir()   # a folder is "executable" too, but cannot be run
            with self.assertRaises(PluginError) as raised:
                load_plugin(folder)
            self.assertIn("process", str(raised.exception))
        finally:
            station.cleanup()


if __name__ == "__main__":
    unittest.main()
