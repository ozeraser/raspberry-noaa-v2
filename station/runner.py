"""The job runner: runs one job's steps and files the results.

What it does, for `python3 -m station run <job id>` (normally started by `at`):
    1. Loads the job record and the plugin, works out the plugin's settings. A job that is
       finished, or that another runner is running right now, is not run again.
    2. Picks a work folder: in RAM ($RAMFS_AUDIO/station/<job>) when plugin.yaml says
       work_dir: ram and enough memory is free (as receive_meteor.sh does), else on the SD card.
    3. Locks the plugin's devices, runs `prepare` (if any) and `acquire`, unlocks. When waiting
       for the devices and prepare left less than MIN_ACQUIRE_SECONDS of the pass, acquire is
       skipped (with the reason in the log) instead of being started with no time.
    4. Copies the raw files acquire produced to the SD card straight away (unless the plugin's
       delete_raw_data setting is true), then applies the retention limits.
    5. Waits until the job's memory fits the budget, runs `process` (if any).
    6. Files a decoded_passes row (when process succeeded and produced files), marks the pass
       done on the Passes page and sends push notifications when push_results is on.
    7. Removes the work folder - but never when the recording could not be saved, because then
       the work folder holds the only copy - and writes the outcome to the job record.
    Every step is logged in plain words to the station log; each step's own output goes to
    $NOAA_HOME/tmp/station/jobs/<job id>/<step>.log (at most MAX_STEP_LOG_BYTES of it).

    Each step runs in its own process group. When a step ends, times out or the runner itself
    is stopped (SIGTERM at shutdown, SIGHUP, Ctrl-C), every process left in that group is
    stopped too: SIGINT first (SatDump closes its files on it), SIGKILL after a grace period.
    The device locks are only let go once the group is gone. Any error inside the job marks
    the job failed instead of leaving it "running".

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
import threading
import time
import traceback
from pathlib import Path
from typing import IO, Any, Callable

from station.context import StationContext
from station.database import PassDatabase
from station.jobs import STATE_FAILED, STATE_FINISHED, STATE_RUNNING, JobLedger, JobRecord
from station.models import Event, describe_time
from station.plugin import Plugin, PluginError
from station.plugin_settings import settings_environment
from station.resources import DeviceLocks, JobLock, MemoryLedger
from station.result_file import StepResult, read_step_result
from station.retention import prune_raw_data

CODE_DIR = Path(__file__).resolve().parent.parent

PREPARE_TIMEOUT_SECONDS = 600
# acquire gets the rest of the pass plus this much, then it is stopped
ACQUIRE_EXTRA_SECONDS = 300
# acquire is skipped when less than this is left of the pass (same margin as the "too late" check)
MIN_ACQUIRE_SECONDS = 30
PROCESS_TIMEOUT_SECONDS = 3600
PUSH_TIMEOUT_SECONDS = 900
MAX_MEMORY_WAIT_SECONDS = 1800
# stopping a step: SIGINT, wait this long, then SIGKILL and wait up to KILL_WAIT_SECONDS
STOP_GRACE_SECONDS = 20
KILL_WAIT_SECONDS = 10
STUCK_GROUP_WAIT_SECONDS = 120
# a step's .log file keeps the first MAX_STEP_LOG_BYTES and the last STEP_LOG_TAIL_BYTES of its
# output, so a noisy program cannot fill the SD card
MAX_STEP_LOG_BYTES = 5 * 1024 * 1024
STEP_LOG_TAIL_BYTES = 64 * 1024
# signals that stop the runner (shutdown, logout, Ctrl-C): the job is wound up cleanly first
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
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


class JobStopped(Exception):
    """Raised inside the runner when it receives a stop signal (see STOP_SIGNALS)."""

    def __init__(self, signal_number: int) -> None:
        self.signal_name = signal.Signals(signal_number).name
        super().__init__(f"the runner was stopped by {self.signal_name}")


def process_group_exists(group_id: int) -> bool:
    """True while any process (even one that has just exited) is still in the group."""
    try:
        os.killpg(group_id, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def copy_capped_output(source: IO[bytes], destination: IO[bytes], max_bytes: int, tail_bytes: int) -> None:
    """Copy a step's output to its log file, keeping the first max_bytes and the last tail_bytes.

    Runs in a thread until the step's output pipe closes. When output was left out, a line
    saying how much is written before the last part.
    """
    written = 0
    left_out = 0
    tail = bytearray()
    try:
        while True:
            chunk = source.read1(65536) if hasattr(source, "read1") else source.read(65536)
            if not chunk:
                break
            if written < max_bytes:
                part = chunk[:max_bytes - written]
                destination.write(part)
                destination.flush()
                written += len(part)
                chunk = chunk[len(part):]
            if chunk:
                tail.extend(chunk)
                if len(tail) > tail_bytes:
                    left_out += len(tail) - tail_bytes
                    del tail[:len(tail) - tail_bytes]
        if tail:
            if left_out:
                destination.write(f"\n[... {left_out} bytes of output left out to protect the SD card; "
                                  f"the last {len(tail)} bytes follow ...]\n".encode())
            destination.write(bytes(tail))
    finally:
        destination.close()
        source.close()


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
        job_lock = JobLock(self.station.state_dir, job_id)
        if not job_lock.acquire():
            # another runner has this job right now (a duplicate at job, or `station run` by hand)
            self.log.error(f"{job_id}: is already being run ({job_lock.holder()}) - nothing done")
            return 1
        try:
            return self.run_locked(record)
        finally:
            job_lock.release()

    def run_locked(self, record: JobRecord) -> int:
        """The rest of run(), while this runner holds the job's lock."""
        job_id = record.job_id
        # reload: the record may have changed while the other runner still held the lock
        record = self.ledger.load(job_id) or record
        if record.state == STATE_FINISHED:
            self.log.error(f"{job_id}: already finished ({record.message}) - nothing done")
            return 1
        if record.state == STATE_RUNNING:
            self.log.warn(f"{job_id}: was left 'running' by a runner that has stopped - running it again")
        plugin = self.context.plugin_named(record.plugin_name)
        if plugin is None:
            return self.finish(record, False, f"plugin '{record.plugin_name}' is missing or broken")
        if not self.context.is_enabled(plugin):
            return self.finish(record, False, f"plugin '{plugin.name}' has been disabled since this job was scheduled")

        event = record.get_event()
        if self.clock() > event.end_unix - MIN_ACQUIRE_SECONDS:
            return self.finish(record, False, f"too late: the pass ended at {describe_time(event.end_unix)}")

        try:
            settings = self.context.settings_for(plugin)
        except PluginError as error:
            return self.finish(record, False, f"the plugin settings are not usable: {error}")
        record.state = STATE_RUNNING
        self.ledger.save(record)
        self.memory.register(job_id, plugin.memory_mb)
        self.log.info(f"{job_id}: starting {plugin.name} for {event.target_name}, pass "
                      f"{describe_time(event.start_unix)} to {describe_time(event.end_unix)}, "
                      f"{event.max_elevation} deg {event.direction or ''}")
        previous_handlers = self.catch_stop_signals()
        try:
            success, message = self.run_steps(record, plugin, event, settings)
        except JobStopped as stop:
            success, message = False, f"stopped by {stop.signal_name} before it was done"
        except Exception as error:  # any crash must still end with a failed record, not "running"
            self.log.error(f"{job_id}: unexpected error: {error}")
            for line in traceback.format_exc().splitlines():
                self.log.debug(f"{job_id}: {line}")
            success, message = False, f"crashed: {type(error).__name__}: {error}"
        finally:
            self.memory.unregister(job_id)
        try:
            return self.finish(record, success, message)
        finally:
            self.restore_signal_handlers(previous_handlers)

    def catch_stop_signals(self) -> dict[int, Any]:
        """Turn the first stop signal into JobStopped, so the job is wound up before exiting.

        Only possible in the main thread (signals are delivered there); elsewhere it does nothing.
        """
        if threading.current_thread() is not threading.main_thread():
            return {}
        stop_requested = []

        def raise_job_stopped(signal_number: int, frame: Any) -> None:
            if stop_requested:
                return  # already winding up; a second signal must not interrupt that
            stop_requested.append(signal_number)
            raise JobStopped(signal_number)

        previous_handlers = {}
        for stop_signal in STOP_SIGNALS:
            previous_handlers[stop_signal] = signal.signal(stop_signal, raise_job_stopped)
        return previous_handlers

    def restore_signal_handlers(self, previous_handlers: dict[int, Any]) -> None:
        for stop_signal, handler in previous_handlers.items():
            signal.signal(stop_signal, handler)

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
        # set to False when the work folder holds the only copy of the recording
        remove_work_dir_afterwards = True
        try:
            acquire_result = self.run_device_steps(record, plugin, event, environment, job_dir)
            if not acquire_result.success:
                return False, f"acquire failed: {acquire_result.message}"
            # a recorder that stopped with an error but left part of the pass: go on, but say so
            note = ""
            if acquire_result.extra.get("partial") is True:
                note = "partial recording - "
                self.log.warn(f"{record.job_id}: acquire made only a partial recording: {acquire_result.message}")
            if not self.keep_raw_data(plugin, settings, environment, acquire_result):
                remove_work_dir_afterwards = False
                note += f"recording not saved, kept in {work_dir} - "
            if plugin.step_path("process") is None:
                return True, f"{note}acquire done: {acquire_result.message}"
            process_result = self.run_process(record, plugin, environment, job_dir, acquire_result)
            if not process_result.success:
                return False, f"{note}process failed: {process_result.message}"
            filed, problem = self.file_results(record, plugin, event, settings, process_result)
            if not filed:
                return False, f"{note}process worked ({process_result.message}) but {problem}"
            return True, f"{note}{process_result.message}"
        finally:
            if remove_work_dir_afterwards:
                self.remove_work_dir(work_dir)
            else:
                self.log.warn(f"{record.job_id}: keeping the work folder {work_dir}: it holds the only copy of "
                              f"the recording (it could not be saved to {environment['RAW_DATA_DIR']})")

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
            # waiting for the devices and prepare take time: look at the clock again
            acquire_seconds = int(event.end_unix - self.clock())
            if acquire_seconds < MIN_ACQUIRE_SECONDS:
                message = (f"too late to record: only {max(acquire_seconds, 0)} s of the pass were left after "
                           f"waiting for the devices and prepare (at least {MIN_ACQUIRE_SECONDS} s needed) - "
                           f"acquire skipped")
                self.log.warn(f"{record.job_id}: {message}")
                result = StepResult("acquire", False, message)
                record.steps["acquire"] = result.to_dict()
                return result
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
                       timeout_seconds: int, cwd: str | None = None) -> tuple[int, bool]:
        """Run a program in its own process group and wait for it (with a time limit).

        Returns (exit code, timed out). Whether it ends by itself, times out or the runner is
        stopped, no process of its group is left running afterwards (see stop_process_group).
        Its output goes to output_path, capped at MAX_STEP_LOG_BYTES (plus the last part).
        """
        output_file = open(output_path, "wb")
        try:
            process = subprocess.Popen(command, cwd=cwd or environment["WORK_DIR"], env=environment,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            output_file.write(f"could not start {command}: {error}\n".encode())
            output_file.close()
            return 127, False
        copier = threading.Thread(target=copy_capped_output, daemon=True,
                                  args=(process.stdout, output_file, MAX_STEP_LOG_BYTES, STEP_LOG_TAIL_BYTES))
        copier.start()
        timed_out = False
        try:
            try:
                exit_code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = -1
            # the program itself may have ended while children it started are still running
            if process_group_exists(process.pid):
                if not timed_out:
                    self.log.warn(f"'{' '.join(command)[:120]}' ended but left processes running; stopping them")
                self.stop_process_group(process)
        except JobStopped:
            self.stop_process_group(process)
            raise
        finally:
            # all writers of the pipe are gone now, so the copier reaches the end of the output
            copier.join(timeout=10)
        return exit_code, timed_out

    def stop_process_group(self, process: subprocess.Popen) -> bool:
        """Stop every process in the program's group; True when the group is gone.

        SIGINT first (SatDump closes its files on it), then SIGKILL to whatever is left - also
        when the program itself has already exited and only its children remain.
        """
        group_id = process.pid
        for stop_signal, wait_seconds in ((signal.SIGINT, STOP_GRACE_SECONDS), (signal.SIGKILL, KILL_WAIT_SECONDS)):
            try:
                os.killpg(group_id, stop_signal)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            if self.wait_for_group_to_end(process, wait_seconds):
                return True
        # a process stuck in the kernel (a USB receiver hanging) can take a while to die; the
        # device locks are held until then, so the next job does not open a busy receiver
        self.log.warn(f"process group {group_id} ({process.args}) is still there after SIGKILL; "
                      f"waiting up to {STUCK_GROUP_WAIT_SECONDS} s before letting go of the devices")
        if self.wait_for_group_to_end(process, STUCK_GROUP_WAIT_SECONDS):
            return True
        self.log.error(f"process group {group_id} ({process.args}) would not stop")
        return False

    def wait_for_group_to_end(self, process: subprocess.Popen, wait_seconds: float) -> bool:
        """Poll until no process of the group is left (real time, not the job's clock)."""
        deadline = time.monotonic() + wait_seconds
        while True:
            process.poll()   # collect the program itself once it exits, so it stops counting
            if not process_group_exists(process.pid):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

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
                      acquire_result: StepResult) -> bool:
        """Copy acquire's files to the SD card now (a crash later cannot lose them), then prune.

        Returns False when a recording that should be kept could not be saved; the caller then
        keeps the work folder, which holds the only copy.
        """
        raw_data_dir = Path(environment["RAW_DATA_DIR"])
        job_id = environment["JOB_ID"]
        all_saved = True
        if not settings.get("delete_raw_data", False):
            try:
                raw_data_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self.log.warn(f"{job_id}: cannot make the folder {raw_data_dir} for the recording: {error}")
                return False
            for file_name in acquire_result.files:
                if not self.copy_raw_file(job_id, Path(file_name), raw_data_dir):
                    all_saved = False
        if plugin.raw_data is not None:
            message = prune_raw_data(self.station.scripts_dir, raw_data_dir,
                                     int(settings.get("raw_keep_days", 0)), int(settings.get("raw_max_mb", 0)),
                                     plugin.raw_data.patterns)
            if message:
                self.log.info(f"{job_id}: {message}")
        return all_saved

    def copy_raw_file(self, job_id: str, source: Path, raw_data_dir: Path) -> bool:
        """Copy one recording; False only when there was something to copy and it failed."""
        if not source.is_file() or source.stat().st_size == 0:
            return True
        destination = raw_data_dir / source.name
        if source.resolve() == destination.resolve():
            return True
        try:
            shutil.copy2(source, destination)
            self.log.info(f"{job_id}: saved the recording to {destination}")
            return True
        except OSError as error:
            self.log.warn(f"{job_id}: could not save the recording to {destination}: {error}")
            # a half-written copy is not a recording; remove it so retention does not count it
            destination.unlink(missing_ok=True)
            return False

    def file_results(self, record: JobRecord, plugin: Plugin, event: Event, settings: dict[str, Any],
                     process_result: StepResult) -> tuple[bool, str]:
        """decoded_passes row + Passes page tick + push notifications.

        Returns (True, "") when filed (or there was nothing to file), otherwise (False, what went
        wrong). The pictures stay where process put them either way.
        """
        if not process_result.files:
            self.log.info(f"{record.job_id}: process produced no files - nothing to show on the web panel")
            return True, ""
        file_base = str(process_result.extra.get("file_base") or event.file_base)
        columns = process_result.extra.get("decoded_pass") or {}
        try:
            pass_id = self.database.file_decoded_pass(event.start_unix, file_base, columns)
        except Exception as error:  # a locked or missing database: keep the pictures, fail the job
            problem = f"the capture could not be filed in {self.database.db_path}: {error}"
            self.log.error(f"{record.job_id}: {problem} (the pictures are kept in {self.station.image_output})")
            return False, problem
        self.log.info(f"{record.job_id}: filed capture '{file_base}' as decoded pass {pass_id} "
                      f"with {len(process_result.files)} file(s)")
        if settings.get("push_results", False):
            self.push_results(record, event, process_result, pass_id)
        return True, ""

    def push_enabled_anywhere(self) -> bool:
        return any(key.startswith("ENABLE_") and key.endswith("_PUSH") and value.lower() == "true"
                   for key, value in self.station.values.items())

    def push_results(self, record: JobRecord, event: Event, process_result: StepResult, pass_id: int) -> None:
        """Hand the files to scripts/push_processors/push_capture.sh (Discord, email, ...).

        Runs in its own process group like a step, so a time-out also stops what it started
        (curl, mail) instead of only the script itself.
        """
        if not self.push_enabled_anywhere():
            return
        push_script = self.station.scripts_dir / "push_processors" / "push_capture.sh"
        environment = clean_base_environment()
        environment.update({
            "PUSH_PASS_ID": str(pass_id),
            "PUSH_SAT_NAME": event.target_name,
            "PUSH_ANNOTATION": str(process_result.extra.get("push_annotation") or event.target_name),
        })
        job_dir = self.ledger.job_dir(record.job_id)
        output_path = job_dir / "push.log"
        self.log.info(f"{record.job_id}: sending push notifications (output in {output_path})")
        exit_code, timed_out = self.start_and_wait([str(push_script), *process_result.files], environment,
                                                   output_path, PUSH_TIMEOUT_SECONDS, cwd=str(job_dir))
        if timed_out:
            self.log.warn(f"{record.job_id}: push notifications failed: stopped after {PUSH_TIMEOUT_SECONDS} s")
        elif exit_code != 0:
            self.log.warn(f"{record.job_id}: push notifications failed: {push_script.name} exited with code {exit_code}")
