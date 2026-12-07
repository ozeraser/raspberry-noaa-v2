"""Command line for the plugin core, so people can check and debug it by hand.

What it does:
    python3 -m station list-plugins [--json]   show plugins, whether they are enabled, settings
    python3 -m station validate                check every plugin.yaml and config/plugins.yml
    python3 -m station schedule [--dry-run] [--plan-source local|external] [--plan-file F]
                                               plan and queue jobs (dry run: only show the plan)
    python3 -m station jobs                    list the core's job records and their state
    python3 -m station run JOB_ID              run one scheduled job now (what `at` calls)
    python3 -m station run-now PLUGIN [--target NAME] [--seconds N] [--elevation E]
                                               make a job for right now and run it (testing)
    python3 -m station unschedule [--dry-run]  remove all of the core's own future jobs and rows
    python3 -m station clear-classic [--dry-run]
                                               remove the classic scheduler's queued METEOR jobs
    Global options: --conf PATH (station settings file), --plugins-dir PATH.

Inputs:
    The command line; ~/.noaa-v2.conf (or STATION_CONF); config/plugins.yml; plugins/.

Example:
    cd ~/raspberry-noaa-v2
    python3 -m station validate && python3 -m station schedule --dry-run
"""
from __future__ import annotations

import argparse
import tempfile
import json
import sys
import time
from pathlib import Path

from station.atqueue import AtQueue
from station.classic import clear_classic_schedule
from station.config import ConfigError
from station.context import StationContext, load_context
from station.database import PassDatabase
from station.jobs import STATE_SCHEDULED, JobLedger, JobRecord
from station.models import Event, describe_time
from station.plan_sources import ExternalPlanSource, LocalPlanSource, PlanSource
from station.plugin import Plugin, PluginError
from station.runner import JobRunner
from station.scheduler import Scheduler
from station.tle import plugin_tle_path, read_tle_entries, write_plugin_tle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m station", description="Plugin core of the station.")
    parser.add_argument("--conf", default=None, help="station settings file (default ~/.noaa-v2.conf)")
    parser.add_argument("--plugins-dir", default=None, help="plugins folder (default $NOAA_HOME/plugins)")
    commands = parser.add_subparsers(dest="command", required=True)

    list_parser = commands.add_parser("list-plugins", help="show the plugins")
    list_parser.add_argument("--json", action="store_true", help="machine-readable output")
    commands.add_parser("validate", help="check all plugins and config/plugins.yml")

    schedule_parser = commands.add_parser("schedule", help="plan and queue jobs")
    schedule_parser.add_argument("--dry-run", action="store_true", help="only show the plan")
    schedule_parser.add_argument("--plan-source", choices=("local", "external"), default=None)
    schedule_parser.add_argument("--plan-file", default=None, help="JSON plan for the external source")

    commands.add_parser("jobs", help="list job records")
    run_parser = commands.add_parser("run", help="run one scheduled job")
    run_parser.add_argument("job_id")

    run_now_parser = commands.add_parser("run-now", help="make a job for now and run it")
    run_now_parser.add_argument("plugin")
    run_now_parser.add_argument("--target", default=None, help="satellite name (default: the plugin's first)")
    run_now_parser.add_argument("--seconds", type=int, default=60, help="how long to acquire")
    run_now_parser.add_argument("--elevation", type=int, default=0, help="max elevation to pretend")
    run_now_parser.add_argument("--no-db-row", action="store_true", help="do not add a predict_passes row")

    unschedule_parser = commands.add_parser("unschedule", help="remove the core's own future jobs")
    unschedule_parser.add_argument("--dry-run", action="store_true")
    classic_parser = commands.add_parser("clear-classic", help="remove queued classic METEOR jobs")
    classic_parser.add_argument("--dry-run", action="store_true")
    return parser


def main(arguments: list[str] | None = None) -> int:
    options = build_parser().parse_args(arguments)
    try:
        # JSON output must stay machine-readable, so log lines are not printed with it
        echo = not getattr(options, "json", False)
        context = load_context(options.conf, options.plugins_dir, echo=echo)
        handler = COMMANDS[options.command]
        return handler(context, options)
    except (ConfigError, PluginError) as error:
        print(f"ERROR : {error}", file=sys.stderr)
        return 2


def command_list_plugins(context: StationContext, options: argparse.Namespace) -> int:
    descriptions = [describe_plugin(context, plugin) for plugin in context.plugins]
    if options.json:
        print(json.dumps(descriptions, indent=2))
        return 0
    for description in descriptions:
        state = "enabled" if description["enabled"] else "disabled"
        print(f"{description['name']} ({state}) - {description['description']}")
        print(f"    devices: {', '.join(description['devices']) or 'none'}   memory: {description['memory_mb']} MB   "
              f"priority: {description['priority']}")
        for target in description["targets"]:
            print(f"    target: {target['type']} {', '.join(target['satellites'])} (TLE: {target['tle_source']})")
        for setting in description["settings"]:
            print(f"    setting {setting['name']} = {setting['value']!r} ({setting['type']}) - {setting['description']}")
    return 0


def describe_plugin(context: StationContext, plugin: Plugin) -> dict:
    """Everything about a plugin as plain data (also what Home Assistant will be offered)."""
    values = context.settings_for(plugin)
    settings = []
    for spec in plugin.settings.values():
        entry = {"name": spec.name, "type": spec.type, "default": spec.default, "value": values[spec.name],
                 "description": spec.description}
        if spec.minimum is not None:
            entry["min"] = spec.minimum
        if spec.maximum is not None:
            entry["max"] = spec.maximum
        if spec.choices:
            entry["choices"] = spec.choices
        settings.append(entry)
    return {
        "name": plugin.name, "description": plugin.description, "enabled": context.is_enabled(plugin),
        "devices": plugin.devices, "memory_mb": plugin.memory_mb, "priority": plugin.priority,
        "targets": [{"type": t.type, "satellites": t.satellites, "tle_source": t.tle_source} for t in plugin.targets],
        "steps": [step for step in ("prepare", "acquire", "process") if plugin.step_path(step)],
        "settings": settings,
    }


def command_validate(context: StationContext, options: argparse.Namespace) -> int:
    problems = list(context.plugin_errors)
    for plugin in context.plugins:
        try:
            context.settings_for(plugin)
        except PluginError as error:
            problems.append(str(error))
    for plugin in context.plugins:
        print(f"OK    {plugin.name} ({plugin.yaml_path})")
    for problem in problems:
        print(f"ERROR {problem}")
    print(f"{len(context.plugins)} plugin(s) loaded, {len(problems)} problem(s)")
    return 1 if problems else 0


def choose_plan_source(context: StationContext, options: argparse.Namespace, dry_run_dir: Path | None) -> PlanSource:
    source_name = options.plan_source or context.station.plugins_file.plan_source
    if source_name == "external":
        plan_file = options.plan_file or context.station.plugins_file.external_plan_file
        return ExternalPlanSource(context.station, context.log, Path(plan_file) if plan_file else None)
    return LocalPlanSource(context.station, context.log, tle_output_dir=dry_run_dir)


def command_schedule(context: StationContext, options: argparse.Namespace) -> int:
    station = context.station
    with tempfile.TemporaryDirectory(prefix="station-dry-run-") as temporary_dir:
        dry_run_dir = Path(temporary_dir) if options.dry_run else None
        scheduler = Scheduler(context, choose_plan_source(context, options, dry_run_dir), AtQueue(),
                              PassDatabase(station.db_file), JobLedger(station.state_dir), dry_run=options.dry_run)
        report = scheduler.run()
    # plan errors: nothing was changed; failed plugins: their old jobs were kept
    return 1 if report.failed or report.plan_errors or report.failed_plugins else 0


def command_jobs(context: StationContext, options: argparse.Namespace) -> int:
    records = JobLedger(context.station.state_dir).all_records()
    if not records:
        print("No job records.")
    for record in sorted(records, key=lambda r: r.get_event().start_unix):
        event = record.get_event()
        print(f"{record.job_id:40} {record.state:10} {describe_time(event.start_unix)}  {event.target_name:14} "
              f"at job {record.at_job_id}  {record.message}")
    return 0


def command_run(context: StationContext, options: argparse.Namespace) -> int:
    station = context.station
    return JobRunner(context, JobLedger(station.state_dir), PassDatabase(station.db_file)).run(options.job_id)


def command_run_now(context: StationContext, options: argparse.Namespace) -> int:
    """Create a job starting now (for testing a plugin by hand) and run it straight away."""
    plugin = context.plugin_named(options.plugin)
    if plugin is None:
        print(f"ERROR : no plugin called '{options.plugin}'", file=sys.stderr)
        return 2
    target = plugin.targets[0]
    target_name = options.target or target.satellites[0]
    now_unix = int(time.time())
    tle_path = plugin_tle_path(plugin, context.station.tmp_dir)
    if not tle_path.exists():
        # Only a real scheduler run (schedule, not --dry-run) writes this file. Without it the process step would get an empty
        # TLE_FILE and MeteorDemod fails with "TLE file open failed", so make it from the downloaded groups.
        write_plugin_tle(plugin, context.station.tmp_dir, context.station.tmp_dir, context.log)
    known = read_tle_entries(tle_path).get(target_name)
    event = Event(plugin_name=plugin.name, target_type=target.type, target_name=target_name,
                  start_unix=now_unix, end_unix=now_unix + options.seconds, max_elevation=options.elevation,
                  norad_id=known.norad_id if known else None, tle_file=str(tle_path) if tle_path.exists() else "",
                  priority=plugin.priority, devices=list(plugin.devices), memory_mb=plugin.memory_mb,
                  process_minutes=plugin.process_minutes, source="run-now")
    ledger = JobLedger(context.station.state_dir)
    database = PassDatabase(context.station.db_file)
    if not options.no_db_row and not database.insert_predicted_pass(event, 0):
        context.log.warn("predict_passes already has a row starting this second; continuing without one")
    ledger.save(JobRecord(job_id=event.job_id, plugin_name=plugin.name, event=event.to_dict(), state=STATE_SCHEDULED))
    context.log.info(f"run-now: made job {event.job_id}")
    return JobRunner(context, ledger, database).run(event.job_id)


def command_unschedule(context: StationContext, options: argparse.Namespace) -> int:
    """Remove the core's own future jobs, e.g. before switching back to the classic scheduler."""
    station = context.station
    scheduler = Scheduler(context, LocalPlanSource(station, context.log), AtQueue(), PassDatabase(station.db_file),
                          JobLedger(station.state_dir), dry_run=options.dry_run)
    if options.dry_run:
        for record in scheduler.ledger.all_records():
            if scheduler.is_replaceable(record):
                context.log.info(f"Would remove {record.job_id} (at job {record.at_job_id})")
        return 0
    removed = scheduler.remove_own_future_jobs()
    context.log.info(f"Removed {removed} future plugin job(s)")
    if scheduler.still_queued_job_ids:
        context.log.error(f"Could not remove {len(scheduler.still_queued_job_ids)} job(s): "
                          f"{', '.join(sorted(scheduler.still_queued_job_ids))}")
        return 1
    return 0


def command_clear_classic(context: StationContext, options: argparse.Namespace) -> int:
    clear_classic_schedule(PassDatabase(context.station.db_file), context.log, options.dry_run)
    return 0


COMMANDS = {
    "list-plugins": command_list_plugins,
    "validate": command_validate,
    "schedule": command_schedule,
    "jobs": command_jobs,
    "run": command_run,
    "run-now": command_run_now,
    "unschedule": command_unschedule,
    "clear-classic": command_clear_classic,
}
