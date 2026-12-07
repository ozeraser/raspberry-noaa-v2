"""Regression tests from the outside code review of 2026-12-07: the job runner and its resources.

One test per review finding, named after it (test_p3_..., test_r7_...). Each one failed on the
code before the fix, except those noted as "not reproduced" in their docstring. They cover
stopping every process a step started, job states after errors, strict result files, the
"too late" check, keeping the only copy of a recording, the log size cap, device and memory
bookkeeping, and atomic job records.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_review_runner -v
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

import station.runner as runner_module
from station.database import PassDatabase
from station.jobs import STATE_FAILED, STATE_RUNNING, JobLedger, JobRecord
from station.models import Event
from station.plugin import load_plugin
from station.resources import DeviceLocks, MemoryLedger
from station.result_file import read_step_result
from station.runner import JobRunner
from station.tests.helpers import (REPO_DIR, TOY_ACQUIRE, TOY_PLUGIN_YAML, TOY_PROCESS, FakeToolsOnPath,
                                   TestStation, read_env_dump)

TOY_PREPARE = """\
    #!/bin/bash
    # Toy prepare step for tests: does nothing and succeeds.
    exit 0
    """

# acquire that keeps running until it is stopped; `exec` makes sleep the step's own process
SLEEPING_ACQUIRE = """\
    #!/bin/bash
    # Toy acquire for tests: notes its process number, then sleeps until stopped.
    echo $$ > "$JOB_DIR/acquire.pid"
    exec sleep 300
    """

# acquire that counts how often it ran, takes a few seconds, then succeeds
COUNTING_ACQUIRE = """\
    #!/bin/bash
    # Toy acquire for tests: counts its runs in the job folder, works for 4 s, then succeeds.
    echo run >> "$JOB_DIR/acquire-runs.txt"
    sleep 4
    printf 'raw data' > "$WORK_DIR/$FILE_BASE.raw"
    python3 -m station.result_file --success --message "counted" --file "$WORK_DIR/$FILE_BASE.raw"
    """


def process_is_gone(pid: int, wait_seconds: float = 5) -> bool:
    """True when the process has ended (zombies count as ended) within wait_seconds."""
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return True
        if state == "Z":
            return True
        time.sleep(0.1)
    return False


def kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class ReviewRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.fake_tools = FakeToolsOnPath(self.station)
        self.fake_tools.__enter__()
        self.now = int(time.time())
        self.leftover_pids: list[int] = []

    def tearDown(self) -> None:
        for pid in self.leftover_pids:
            kill_quietly(pid)
        self.fake_tools.__exit__()
        for folder in self.station.root.rglob("*"):
            if folder.is_dir():
                folder.chmod(0o755)
        self.station.cleanup()

    def prepare_job(self, steps: dict[str, str], end_offset: int = 30, yaml_text: str = TOY_PLUGIN_YAML,
                    clock=None) -> tuple[JobRunner, JobRecord]:
        self.station.add_plugin("toy", yaml_text, steps)
        context = self.station.context()
        plugin = context.plugin_named("toy")
        event = Event(plugin_name="toy", target_type="satellite_pass", target_name="METEOR-M2 3",
                      start_unix=self.now - 10, end_unix=self.now + end_offset, max_elevation=44,
                      start_azimuth=200, azimuth_at_max=250, norad_id=57166, tle_file="/nowhere/toy.tle",
                      priority=5, devices=list(plugin.devices), memory_mb=50)
        ledger = JobLedger(context.station.state_dir)
        record = JobRecord(job_id=event.job_id, plugin_name="toy", event=event.to_dict(), at_job_id=3)
        ledger.save(record)
        database = PassDatabase(self.station.db_path)
        database.insert_predicted_pass(event, 3)
        runner = JobRunner(context, ledger, database, sleep=lambda seconds: None,
                           clock=clock or (lambda: float(self.now)))
        runner.device_wait_seconds = 0
        return runner, record

    def step_environment(self) -> dict[str, str]:
        return dict(os.environ, WORK_DIR=str(self.station.root))

    # ----- P3 ----------------------------------------------------------------------------------

    def test_p3_time_out_stops_children_that_ignore_sigint(self) -> None:
        runner, _ = self.prepare_job({"acquire": TOY_ACQUIRE})
        pid_file = self.station.root / "child.pid"
        # the child ignores SIGINT; the step itself (bash) dies on it and leaves the child behind
        timed_out_step = f"(trap '' INT; exec sleep 300) & echo $! > {pid_file}; sleep 30"
        # the step ends by itself but leaves a child running
        finished_step = f"(exec sleep 300) & echo $! > {pid_file}; exit 0"
        with mock.patch.object(runner_module, "STOP_GRACE_SECONDS", 2, create=True):
            for script, time_limit in ((timed_out_step, 1), (finished_step, 30)):
                with self.subTest(script=script):
                    pid_file.unlink(missing_ok=True)
                    runner.start_and_wait(["bash", "-c", script], self.step_environment(),
                                          self.station.root / "step.log", time_limit)
                    child_pid = int(pid_file.read_text())
                    self.leftover_pids.append(child_pid)
                    self.assertTrue(process_is_gone(child_pid),
                                    "no process of the step's group may survive (it would hold the SDR)")

    # ----- P4 ----------------------------------------------------------------------------------

    def test_p4_crash_marks_failed_and_running_job_is_not_run_twice(self) -> None:
        # a: an unexpected error inside the steps must end in a failed record, not "running"
        runner, record = self.prepare_job({"acquire": TOY_ACQUIRE})
        with mock.patch.object(runner, "run_steps", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(runner.run(record.job_id), 1)
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FAILED)
        self.assertIn("No space left on device", saved.message)

        # b: a second runner for a job that is running right now must not start it again
        self.station.cleanup()
        self.station = TestStation()
        self.fake_tools.__exit__()
        self.fake_tools = FakeToolsOnPath(self.station)
        self.fake_tools.__enter__()
        deviceless_yaml = TOY_PLUGIN_YAML.replace("devices: [sdr]", "devices: []")
        runner, record = self.prepare_job({"acquire": COUNTING_ACQUIRE}, end_offset=120, yaml_text=deviceless_yaml)
        runner.clock = time.time
        first_runner = subprocess.Popen(["python3", "-m", "station", "run", record.job_id], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, env=self.station.environment(),
                                        cwd=str(self.station.home))
        runs_file = runner.ledger.job_dir(record.job_id) / "acquire-runs.txt"
        deadline = time.monotonic() + 30
        while not runs_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(runs_file.exists(), "the first runner should have started acquire")
        self.assertEqual(runner.run(record.job_id), 1, "the duplicate run must be refused")
        self.assertEqual(runner.ledger.load(record.job_id).state, STATE_RUNNING,
                         "the duplicate run must not change the running job's record")
        first_runner.communicate(timeout=60)
        self.assertEqual(runs_file.read_text().count("run"), 1, "acquire must run only once")

    # ----- P5 ----------------------------------------------------------------------------------

    def test_p5_database_failure_is_not_success(self) -> None:
        runner, record = self.prepare_job({"acquire": TOY_ACQUIRE, "process": TOY_PROCESS})
        with mock.patch.object(runner.database, "file_decoded_pass",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(runner.run(record.job_id), 1)
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FAILED)
        self.assertIn("database is locked", saved.message)
        self.assertEqual(len(list(self.station.images.glob("*-toy.jpg"))), 1, "the pictures must be kept")

    # ----- P6 ----------------------------------------------------------------------------------

    def test_p6_result_file_is_validated_strictly(self) -> None:
        result_path = self.station.root / "acquire.json"
        bad_results = {
            "files is null": {"success": True, "files": None},
            "success is a string": {"success": "false", "files": []},
            "success is a number": {"success": 1},
            "a file name is not text": {"success": True, "files": [3]},
            "decoded_pass is not an object": {"success": True, "files": [], "decoded_pass": "daylight"},
        }
        for description, content in bad_results.items():
            with self.subTest(description):
                result_path.write_text(json.dumps(content))
                result = read_step_result("acquire", result_path, 0)
                self.assertFalse(result.success, f"{description} must not count as success")
                self.assertIn("not usable", result.message)
        result_path.write_text(json.dumps({"success": True, "message": "ok", "files": ["/tmp/x.cadu"]}))
        self.assertTrue(read_step_result("acquire", result_path, 0).success)

    # ----- P9 ----------------------------------------------------------------------------------

    def test_p9_no_acquire_with_zero_seconds_left(self) -> None:
        fake_time = {"now": float(self.now)}
        runner, record = self.prepare_job({"prepare": TOY_PREPARE, "acquire": TOY_ACQUIRE}, end_offset=60,
                                          clock=lambda: fake_time["now"])
        real_run_step = runner.run_step

        def slow_prepare(step, *arguments, **keywords):
            result = real_run_step(step, *arguments, **keywords)
            if step == "prepare":
                fake_time["now"] = float(self.now + 55)   # prepare took almost the whole pass
            return result

        with mock.patch.object(runner, "run_step", side_effect=slow_prepare):
            self.assertEqual(runner.run(record.job_id), 1)
        saved = runner.ledger.load(record.job_id)
        self.assertIn("too late to record", saved.message)
        self.assertFalse((runner.ledger.job_dir(record.job_id) / "acquire.env").exists(), "acquire must not start")

    # ----- P10 ---------------------------------------------------------------------------------

    @unittest.skipIf(os.geteuid() == 0, "root can write to read-only folders")
    def test_p10_work_dir_kept_when_raw_copy_fails(self) -> None:
        runner, record = self.prepare_job({"acquire": TOY_ACQUIRE, "process": TOY_PROCESS})
        raw_data_dir = self.station.audio / "toy"
        raw_data_dir.mkdir(parents=True)
        raw_data_dir.chmod(0o555)   # the SD-card folder cannot be written (card full, wrong owner)
        runner.run(record.job_id)
        acquire_env = read_env_dump(runner.ledger.job_dir(record.job_id) / "acquire.env")
        work_dir = Path(acquire_env["WORK_DIR"])
        recording = work_dir / f"{acquire_env['FILE_BASE']}.raw"
        self.assertTrue(recording.exists(), "the only copy of the recording must not be deleted")
        self.assertIn("recording not saved", runner.ledger.load(record.job_id).message)

    # ----- P12 ---------------------------------------------------------------------------------

    def test_p12_step_log_is_capped(self) -> None:
        runner, _ = self.prepare_job({"acquire": TOY_ACQUIRE})
        log_path = self.station.root / "noisy.log"
        noisy_step = "head -c 300000 /dev/zero | tr '\\0' 'x'; echo; echo LAST LINE"
        with mock.patch.object(runner_module, "MAX_STEP_LOG_BYTES", 10000, create=True), \
                mock.patch.object(runner_module, "STEP_LOG_TAIL_BYTES", 1000, create=True):
            exit_code, timed_out = runner.start_and_wait(["bash", "-c", noisy_step], self.step_environment(),
                                                         log_path, 30)
        self.assertEqual((exit_code, timed_out), (0, False))
        self.assertLess(log_path.stat().st_size, 10000 + 1000 + 300, "the log must be capped")
        log_text = log_path.read_text()
        self.assertIn("left out", log_text)
        self.assertTrue(log_text.rstrip().endswith("LAST LINE"), "the end of the output is kept for debugging")

    # ----- P13 (PLAUSIBLE) ---------------------------------------------------------------------

    def test_p13_stopping_the_runner_stops_its_job(self) -> None:
        runner, record = self.prepare_job({"acquire": SLEEPING_ACQUIRE}, end_offset=600)
        runner_process = subprocess.Popen(["python3", "-m", "station", "run", record.job_id], stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, env=self.station.environment(),
                                          cwd=str(self.station.home))
        self.leftover_pids.append(runner_process.pid)
        pid_file = runner.ledger.job_dir(record.job_id) / "acquire.pid"
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        acquire_pid = int(pid_file.read_text())
        self.leftover_pids.append(acquire_pid)

        runner_process.send_signal(signal.SIGTERM)   # what a shutdown does to the at job
        runner_process.communicate(timeout=60)
        self.assertTrue(process_is_gone(acquire_pid), "the recorder must not keep running after the runner stops")
        saved = runner.ledger.load(record.job_id)
        self.assertEqual(saved.state, STATE_FAILED)
        self.assertIn("SIGTERM", saved.message)
        self.assertEqual(list((self.station.home / "tmp" / "station" / "running").glob("*.json")), [],
                         "the memory ledger entry must be removed")

    # ----- P18 ---------------------------------------------------------------------------------

    def test_p18_reused_pid_does_not_keep_a_dead_job_alive(self) -> None:
        state_dir = self.station.home / "tmp" / "station"
        ledger = MemoryLedger(state_dir)
        ledger.register("this-job", 100)
        entry = json.loads((state_dir / "running" / "this-job.json").read_text())
        self.assertIn("pid_start", entry, "an entry must remember when its process started")
        # a dead job's entry whose process number now belongs to another (running) process
        stale_entry = {"job_id": "dead-job", "memory_mb": 200, "pid": os.getppid(), "pid_start": "1"}
        (state_dir / "running" / "dead-job.json").write_text(json.dumps(stale_entry))
        self.assertEqual(ledger.others_memory_mb("this-job"), 0)
        self.assertEqual(list((state_dir / "running").glob("*.tmp")), [], "entries are written atomically")

    # ----- P19 ---------------------------------------------------------------------------------

    def test_p19_device_locks_released_when_entering_fails(self) -> None:
        state_dir = self.station.home / "tmp" / "station"
        (state_dir / "locks" / "b.lock").mkdir(parents=True)   # opening b's lock file fails
        locks = DeviceLocks(state_dir, ["a", "b"], "job", wait_seconds=0)
        with self.assertRaises(OSError):
            locks.__enter__()
        with open(state_dir / "locks" / "a.lock", "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.fail("the lock on device 'a' was not released after locking 'b' failed")

    # ----- P22 ---------------------------------------------------------------------------------

    def test_p22_job_record_writes_are_flushed_and_unique(self) -> None:
        ledger = JobLedger(self.station.home / "tmp" / "station")
        record = JobRecord(job_id="toy-20261207-010203", plugin_name="toy", event={})
        # another writer's temporary file with the old fixed name must not get in the way
        (ledger.jobs_dir / "toy-20261207-010203.json.tmp").mkdir(parents=True)
        real_fsync = os.fsync
        with mock.patch("os.fsync", side_effect=real_fsync) as fsync:
            ledger.save(record)
        self.assertEqual(ledger.load(record.job_id).job_id, record.job_id)
        self.assertGreater(fsync.call_count, 0, "the record must be flushed to the card")

    # ----- R6 (PLAUSIBLE) ----------------------------------------------------------------------

    def test_r6_ram_work_dir_threshold_covers_a_full_recording(self) -> None:
        """Not reproduced: the meteor threshold already covers the longest pass's .cadu.

        A .cadu holds the Viterbi-decoded stream: 72k symbols/s x 2 bits / 2 = 72 kbit/s
        (80 kbit/s with 80k interleaving), so a 16-minute pass is at most 9.6 MB. The plugin
        asks for ram_min_free_mb (10 MB, the same as the classic METEOR_M2_MEMORY_THRESHOLD).
        """
        plugin = load_plugin(REPO_DIR / "plugins" / "meteor-lrpt")
        longest_pass_seconds = 16 * 60
        largest_cadu_mb = 80000 / 8 * longest_pass_seconds / 1e6
        self.assertEqual(plugin.work_dir, "ram")
        self.assertGreaterEqual(plugin.ram_min_free_mb, largest_cadu_mb)

    # ----- R7 (PLAUSIBLE) ----------------------------------------------------------------------

    def test_r7_push_time_out_stops_children(self) -> None:
        self.station.write_conf({"ENABLE_DISCORD_PUSH": "true"})
        runner, record = self.prepare_job({"acquire": TOY_ACQUIRE})
        pid_file = self.station.root / "push-child.pid"
        push_dir = self.station.home / "scripts" / "push_processors"
        push_dir.mkdir(parents=True)
        (push_dir / "push_capture.sh").write_text(f"#!/bin/bash\n(exec sleep 300) & echo $! > {pid_file}\nsleep 300\n")
        (push_dir / "push_capture.sh").chmod(0o755)
        event = record.get_event()
        process_result = read_step_result("process", self.station.root / "none.json", 0)
        process_result.files = ["/tmp/picture.jpg"]
        real_run = subprocess.run

        def run_with_short_time_limit(*arguments, **keywords):
            keywords["timeout"] = min(keywords.get("timeout") or 1, 1)
            return real_run(*arguments, **keywords)

        runner.ledger.job_dir(record.job_id).mkdir(parents=True, exist_ok=True)
        with mock.patch.object(runner_module, "PUSH_TIMEOUT_SECONDS", 1, create=True), \
                mock.patch.object(runner_module, "STOP_GRACE_SECONDS", 2, create=True), \
                mock.patch.object(runner_module.subprocess, "run", side_effect=run_with_short_time_limit):
            runner.push_results(record, event, process_result, pass_id=1)
        child_pid = int(pid_file.read_text())
        self.leftover_pids.append(child_pid)
        self.assertTrue(process_is_gone(child_pid), "what the push script started must be stopped too")


if __name__ == "__main__":
    unittest.main()
