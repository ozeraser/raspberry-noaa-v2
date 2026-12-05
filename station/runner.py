"""The job runner: runs one job's steps and files the results.

What it does, for `python3 -m station run <job id>` (normally started by `at`):
    1. Loads the job record and the plugin, works out the plugin's settings.
    2. Picks a work folder: in RAM ($RAMFS_AUDIO/station/<job>) when plugin.yaml says
       work_dir: ram and enough memory is free (as receive_meteor.sh does), else on the SD card.
    3. Locks the plugin's devices, runs `prepare` (if any) and `acquire`, unlocks.
    4. Copies the raw files acquire produced to the SD card straight away (unless the plugin's
       delete_raw_data setting is true), then applies the retention limits.
    5. Waits until the job's memory fits the budget, runs `process` (if any).
    6. Files a decoded_passes row (when process succeeded and produced files), marks the pass
       done on the Passes page and sends push notifications when push_results is on.
    7. Removes the work folder and writes the outcome to the job record.
    Every step is logged in plain words to the station log; each step's own output goes to
    $NOAA_HOME/tmp/station/jobs/<job id>/<step>.log.

Inputs:
    A StationContext, the job ledger and the database.

Example:
    exit_code = JobRunner(context, JobLedger(context.station.state_dir),
                          PassDatabase(context.station.db_file)).run("meteor-lrpt-20261203-114302")
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from station.context import StationContext
from station.database import PassDatabase
from station.jobs import STATE_FAILED, STATE_FINISHED, STATE_RUNNING, JobLedger, JobRecord
from station.models import Event, describe_time
from station.plugin import Plugin
from station.plugin_settings import settings_environment
from station.resources import DeviceLocks, MemoryLedger
from station.result_file import StepResult, read_step_result
from station.retention import prune_raw_data

CODE_DIR = Path(__file__).resolve().parent.parent

PREPARE_TIMEOUT_SECONDS = 600
# acquire gets the rest of the pass plus this much, then it is stopped
ACQUIRE_EXTRA_SECONDS = 300
PROCESS_TIMEOUT_SECONDS = 3600
MAX_MEMORY_WAIT_SECONDS = 1800
# Desktop-session variables that `at` copies from whoever scheduled the job. schedule.sh drops
# them because wkhtmltoimage (picture annotation) fails when it finds a display it cannot open.
SESSION_VARIABLE_MARKERS = ("WAYLAND", "WAYFIRE", "SESSION", "TERM", "GIO_", "DISPLAY", "GPG", "QT_", "SAL", "XDG_")


def available_memory_mb() -> int | None:
    """MemAvailable from /proc/meminfo (what `free -m` shows as "available")."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def clean_base_environment() -> dict[str, str]:
    """The current environment without desktop-session variables."""
    environment = {key: value for key, value in os.environ.items()
                   if not any(marker in key for marker in SESSION_VARIABLE_MARKERS)}
    user = environment.get("USER", "station")
    environment["XDG_RUNTIME_DIR"] = f"/tmp/runtime-{user}"
    existing_path = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = str(CODE_DIR) + (os.pathsep + existing_path if existing_path else "")
    return environment


class JobRunner:
    def __init__(self, context: StationContext, ledger: JobLedger, database: PassDatabase,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time) -> None:
        self.context = context
        self.station = context.station
        self.log = context.log
        self.ledger = ledger
        self.database = database
        self.sleep = sleep
        self.clock = clock
        self.memory = MemoryLedger(self.station.state_dir)
        # how long to wait for a device the previous job is still letting go of
        self.device_wait_seconds = 60

    # ----- the whole job -------------------------------------------------------------------

    def run(self, job_id: str) -> int:
        """Run one job. Returns 0 when it finished well, 1 otherwise."""
        record = self.ledger.load(job_id)
        if record is None:
            self.log.error(f"{job_id}: no such job record in {self.ledger.jobs_dir}")
            return 1
        if record.state == STATE_FINISHED:
            # leave the record of the good run alone; the pass is over, so acquire cannot run again
            self.log.error(f"{job_id}: already finished ({record.message}) - nothing done")
            return 1
        plugin = self.context.plugin_named(record.plugin_name)
        if plugin is None:
            return self.finish(record, False, f"plugin '{record.plugin_name}' is missing or broken")
        if not self.context.is_enabled(plugin):
            return self.finish(record, False, f"plugin '{plugin.name}' has been disabled since this job was scheduled")

        event = record.get_event()
        if self.clock() > event.end_unix - 30:
            return self.finish(record, False, f"too late: the pass ended at {describe_time(event.end_unix)}")

        settings = self.context.settings_for(plugin)
        record.state = STATE_RUNNING
        self.ledger.save(record)
        self.memory.register(job_id, plugin.memory_mb)
        self.log.info(f"{job_id}: starting {plugin.name} for {event.target_name}, pass "
                      f"{describe_time(event.start_unix)} to {describe_time(event.end_unix)}, "
                      f"{event.max_elevation} deg {event.direction or ''}")
        try:
            success, message = self.run_steps(record, plugin, event, settings)
        finally:
            self.memory.unregister(job_id)
        return self.finish(record, success, message)

    def finish(self, record: JobRecord, success: bool, message: str) -> int:
        record.state = STATE_FINISHED if success else STATE_FAILED
        record.message = message
        self.ledger.save(record)
        if success:
            self.log.info(f"{record.job_id}: finished - {message}")
        else:
            self.log.warn(f"{record.job_id}: failed - {message}")
        return 0 if success else 1

    def run_steps(self, record: JobRecord, plugin: Plugin, event: Event,
                  settings: dict[str, Any]) -> tuple[bool, str]:
        """Steps 2 to 7 of the module description."""
        job_dir = self.ledger.job_dir(record.job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        work_dir, in_ram = self.choose_work_dir(plugin, record.job_id)
        environment = self.job_environment(record, plugin, event, settings, work_dir, in_ram)
        try:
            acquire_result = self.run_device_steps(record, plugin, event, environment, job_dir)
            if not acquire_result.success:
                return False, f"acquire failed: {acquire_result.message}"
            self.keep_raw_data(plugin, settings, environment, acquire_result)
            if plugin.step_path("process") is None:
                return True, f"acquire done: {acquire_result.message}"
            process_result = self.run_process(record, plugin, environment, job_dir, acquire_result)
            if not process_result.success:
                return False, f"process failed: {process_result.message}"
            self.file_results(record, plugin, event, settings, process_result)
            return True, process_result.message
        finally:
            self.remove_work_dir(work_dir)

    # ----- folders and environment ---------------------------------------------------------

    def choose_work_dir(self, plugin: Plugin, job_id: str) -> tuple[Path, bool]:
        """RAM when asked for and there is room, otherwise the SD card."""
        if plugin.work_dir == "ram":
            free_mb = available_memory_mb()
            ram_dir = self.station.ramfs_audio / "station" / job_id
            if free_mb is not None and free_mb >= plugin.ram_min_free_mb and self.station.ramfs_audio.is_dir():
                ram_dir.mkdir(parents=True, exist_ok=True)
                self.log.info(f"{job_id}: working in RAM ({ram_dir}); {free_mb} MB free, {plugin.ram_min_free_mb} MB needed")
                return ram_dir, True
            self.log.info(f"{job_id}: not enough free memory or no RAM disk ({free_mb} MB free, "
                          f"{plugin.ram_min_free_mb} MB needed) - working on the SD card")
        disk_dir = self.station.state_dir / "work" / job_id
        disk_dir.mkdir(parents=True, exist_ok=True)
        return disk_dir, False

    def remove_work_dir(self, work_dir: Path) -> None:
        if os.environ.get("STATION_KEEP_WORK_DIR") == "1":
            self.log.info(f"keeping the work folder {work_dir} (STATION_KEEP_WORK_DIR=1)")
            return
        shutil.rmtree(work_dir, ignore_errors=True)

    def raw_data_dir(self, plugin: Plugin) -> Path:
        folder = plugin.raw_data.folder if plugin.raw_data else plugin.name
        return self.station.audio_output / folder

    def job_environment(self, record: JobRecord, plugin: Plugin, event: Event, settings: dict[str, Any],
                        work_dir: Path, in_ram: bool) -> dict[str, str]:
        """The environment variables every step gets (see docs/plugins.md for the list)."""
        environment = clean_base_environment()
        values = {
            "PLUGIN_NAME": plugin.name,
            "PLUGIN_DIR": str(plugin.folder),
            "JOB_ID": record.job_id,
            "JOB_DIR": str(self.ledger.job_dir(record.job_id)),
            "TARGET_TYPE": event.target_type,
            "TARGET_NAME": event.target_name,
            "NORAD_ID": "" if event.norad_id is None else str(event.norad_id),
            "TLE_FILE": event.tle_file,
            "PASS_START_UNIX": str(event.start_unix),
            "PASS_END_UNIX": str(event.end_unix),
            "PASS_DURATION_SECONDS": str(event.duration_seconds),
            "MAX_ELEVATION": str(event.max_elevation),
            "START_AZIMUTH": "" if event.start_azimuth is None else str(event.start_azimuth),
            "AZIMUTH_AT_MAX": "" if event.azimuth_at_max is None else str(event.azimuth_at_max),
            "DIRECTION": event.direction or "",
            "PASS_SIDE": event.pass_side,
            "FILE_BASE": event.file_base,
            "WORK_DIR": str(work_dir),
            "WORK_DIR_IN_RAM": "true" if in_ram else "false",
            "RAW_DATA_DIR": str(self.raw_data_dir(plugin)),
            "OUTPUT_DIR": str(self.station.image_output),
            "THUMB_DIR": str(self.station.image_output / "thumb"),
            "STATION_HOME": str(self.station.noaa_home),
            "STATION_CONFIG": str(self.station.conf_path),
            "STATION_DB_FILE": str(self.station.db_file),
            "STATION_LATITUDE": self.station.latitude,
            "STATION_LONGITUDE": self.station.longitude,
            "STATION_ALTITUDE": self.station.altitude,
            "LOG_FILE": str(self.station.log_file),
            "LOG_LEVEL": self.station.log_level,
        }
        environment.update(values)
        environment.update(settings_environment(settings))
        return environment

    # ----- steps ---------------------------------------------------------------------------

    def run_device_steps(self, record: JobRecord, plugin: Plugin, event: Event,
                         environment: dict[str, str], job_dir: Path) -> StepResult:
        """prepare + acquire while holding the plugin's device locks."""
        with DeviceLocks(self.station.state_dir, plugin.devices, record.job_id,
                         wait_seconds=self.device_wait_seconds, sleep=self.sleep) as locks:
            if not locks.acquired:
                holder = locks.holder_of(locks.busy_device)
                return StepResult("acquire", False, f"the {locks.busy_device} is busy ({holder})")
            others_mb = self.memory.others_memory_mb(record.job_id)
            if others_mb + plugin.memory_mb > self.station.plugins_file.memory_budget_mb:
                # recording cannot wait for the satellite, so only warn
                self.log.warn(f"{record.job_id}: other jobs use {others_mb} MB; with this one that is over the "
                              f"{self.station.plugins_file.memory_budget_mb} MB budget - starting anyway")
            if plugin.step_path("prepare") is not None:
                prepare_result = self.run_step("prepare", record, plugin, environment, job_dir, PREPARE_TIMEOUT_SECONDS)
                record.steps["prepare"] = prepare_result.to_dict()
                if not prepare_result.success:
                    return StepResult("acquire", False, f"prepare failed: {prepare_result.message}")
            acquire_seconds = max(0, int(event.end_unix - self.clock()))
            acquire_environment = dict(environment, ACQUIRE_SECONDS=str(acquire_seconds))
            acquire_result = self.run_step("acquire", record, plugin, acquire_environment, job_dir,
                                           acquire_seconds + ACQUIRE_EXTRA_SECONDS)
            record.steps["acquire"] = acquire_result.to_dict()
            return acquire_result

    def run_process(self, record: JobRecord, plugin: Plugin, environment: dict[str, str],
                    job_dir: Path, acquire_result: StepResult) -> StepResult:
        """Wait for memory, then run process with the acquired files."""
        fitted, waited = self.memory.wait_for_room(record.job_id, plugin.memory_mb,
                                                   self.station.plugins_file.memory_budget_mb,
                                                   MAX_MEMORY_WAIT_SECONDS, self.sleep)
        if waited:
            self.log.info(f"{record.job_id}: waited {waited} s for other jobs to free memory")
        if not fitted:
            self.log.warn(f"{record.job_id}: memory still short after {waited} s - processing anyway")
        process_environment = dict(environment,
                                   RAW_FILES="\n".join(acquire_result.files),
                                   ACQUIRE_RESULT_FILE=str(job_dir / "acquire.json"))
        result = self.run_step("process", record, plugin, process_environment, job_dir,
                               PROCESS_TIMEOUT_SECONDS, plugin.process_nice)
        record.steps["process"] = result.to_dict()
        return result

    def run_step(self, step: str, record: JobRecord, plugin: Plugin, environment: dict[str, str],
                 job_dir: Path, timeout_seconds: int, nice_level: int = 0) -> StepResult:
        """Run one step program, wait for it (with a time limit) and read its result file."""
        program = plugin.step_path(step)
        result_path = job_dir / f"{step}.json"
        result_path.unlink(missing_ok=True)
        output_path = job_dir / f"{step}.log"
        command = [str(program)]
        if nice_level > 0:
            command = ["nice", "-n", str(nice_level), *command]
        step_environment = dict(environment, STEP=step, RESULT_FILE=str(result_path))

        self.log.info(f"{record.job_id}: running {step} (output in {output_path})")
        started = self.clock()
        exit_code, timed_out = self.start_and_wait(command, step_environment, output_path, timeout_seconds)
        result = read_step_result(step, result_path, exit_code)
        if timed_out:
            result.success = False
            result.message = f"stopped after {timeout_seconds} s (time limit). {result.message}"
        seconds = int(self.clock() - started)
        if result.success:
            self.log.info(f"{record.job_id}: {step} worked in {seconds} s - {result.message}")
        else:
            self.log.warn(f"{record.job_id}: {step} failed after {seconds} s - {result.message}")
            self.log_output_tail(record.job_id, step, output_path)
        return result

    def start_and_wait(self, command: list[str], environment: dict[str, str], output_path: Path,
                       timeout_seconds: int) -> tuple[int, bool]:
        """Start the program in its own process group so a time-out stops its children too."""
        with open(output_path, "w", encoding="utf-8") as output:
            try:
                process = subprocess.Popen(command, cwd=environment["WORK_DIR"], env=environment,
                                           stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as error:
                output.write(f"could not start {command}: {error}\n")
                return 127, False
            try:
                return process.wait(timeout=timeout_seconds), False
            except subprocess.TimeoutExpired:
                self.stop_process_group(process)
                return -1, True

    def stop_process_group(self, process: subprocess.Popen) -> None:
        """SIGINT first (SatDump closes its files on it), then SIGKILL if it will not stop."""
        for stop_signal, grace_seconds in ((signal.SIGINT, 20), (signal.SIGKILL, 5)):
            try:
                os.killpg(process.pid, stop_signal)
            except ProcessLookupError:
                return
            try:
                process.wait(timeout=grace_seconds)
                return
            except subprocess.TimeoutExpired:
                continue

    def log_output_tail(self, job_id: str, step: str, output_path: Path, line_count: int = 10) -> None:
        """Copy the last lines of a failed step's output into the station log."""
        try:
            lines = output_path.read_text(encoding="utf-8", errors="replace").splitlines()[-line_count:]
        except OSError:
            return
        for line in lines:
            self.log.warn(f"{job_id}: {step} output: {line}")

    # ----- after acquire / after process -----------------------------------------------------

    def keep_raw_data(self, plugin: Plugin, settings: dict[str, Any], environment: dict[str, str],
                      acquire_result: StepResult) -> None:
        """Copy acquire's files to the SD card now (a crash later cannot lose them), then prune."""
        raw_data_dir = Path(environment["RAW_DATA_DIR"])
        job_id = environment["JOB_ID"]
        if not settings.get("delete_raw_data", False):
            raw_data_dir.mkdir(parents=True, exist_ok=True)
            for file_name in acquire_result.files:
                self.copy_raw_file(job_id, Path(file_name), raw_data_dir)
        if plugin.raw_data is not None:
            message = prune_raw_data(self.station.scripts_dir, raw_data_dir,
                                     int(settings.get("raw_keep_days", 0)), int(settings.get("raw_max_mb", 0)),
                                     plugin.raw_data.patterns)
            if message:
                self.log.info(f"{job_id}: {message}")

    def copy_raw_file(self, job_id: str, source: Path, raw_data_dir: Path) -> None:
        if not source.is_file() or source.stat().st_size == 0:
            return
        destination = raw_data_dir / source.name
        if source.resolve() == destination.resolve():
            return
        try:
            shutil.copy2(source, destination)
            self.log.info(f"{job_id}: saved the recording to {destination}")
        except OSError as error:
            self.log.warn(f"{job_id}: could not save the recording to {destination}: {error}")

    def file_results(self, record: JobRecord, plugin: Plugin, event: Event, settings: dict[str, Any],
                     process_result: StepResult) -> None:
        """decoded_passes row + Passes page tick + push notifications."""
        if not process_result.files:
            self.log.info(f"{record.job_id}: process produced no files - nothing to show on the web panel")
            return
        file_base = str(process_result.extra.get("file_base") or event.file_base)
        columns = process_result.extra.get("decoded_pass") or {}
        try:
            pass_id = self.database.file_decoded_pass(event.start_unix, file_base, columns)
        except Exception as error:  # a locked or missing database must not lose the pictures
            self.log.error(f"{record.job_id}: could not file the capture in {self.database.db_path}: {error}")
            return
        self.log.info(f"{record.job_id}: filed capture '{file_base}' as decoded pass {pass_id} "
                      f"with {len(process_result.files)} file(s)")
        if settings.get("push_results", False):
            self.push_results(record, event, process_result, pass_id)

    def push_enabled_anywhere(self) -> bool:
        return any(key.startswith("ENABLE_") and key.endswith("_PUSH") and value.lower() == "true"
                   for key, value in self.station.values.items())

    def push_results(self, record: JobRecord, event: Event, process_result: StepResult, pass_id: int) -> None:
        """Hand the files to scripts/push_processors/push_capture.sh (Discord, email, ...)."""
        if not self.push_enabled_anywhere():
            return
        push_script = self.station.scripts_dir / "push_processors" / "push_capture.sh"
        environment = clean_base_environment()
        environment.update({
            "PUSH_PASS_ID": str(pass_id),
            "PUSH_SAT_NAME": event.target_name,
            "PUSH_ANNOTATION": str(process_result.extra.get("push_annotation") or event.target_name),
        })
        output_path = self.ledger.job_dir(record.job_id) / "push.log"
        self.log.info(f"{record.job_id}: sending push notifications (output in {output_path})")
        with open(output_path, "w", encoding="utf-8") as output:
            try:
                subprocess.run([str(push_script), *process_result.files], env=environment, stdout=output,
                               stderr=subprocess.STDOUT, timeout=900)
            except (OSError, subprocess.TimeoutExpired) as error:
                self.log.warn(f"{record.job_id}: push notifications failed: {error}")
