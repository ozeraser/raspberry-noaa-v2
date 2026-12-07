"""Plan sources: where the list of upcoming observations comes from.

What it does:
    LocalPlanSource (the default) works the plan out on the station itself: for every enabled
    plugin it predicts the passes of the plugin's satellites with `predict`, then drops passes
    that peak below the plugin's `min_elevation` setting or start while the sun is lower than its
    `schedule_sun_min_elevation` setting (as scripts/schedule_captures.sh does).

    ExternalPlanSource takes a ready-made plan instead - for example Home Assistant's capture
    plan, which a later MQTT step will deliver. Each entry looks like
        {"norad": 57166, "name": "METEOR-M2 3", "start_unix": 1764762182,
         "end_unix": 1764763094, "max_elevation": 54, "record": true}
    Entries with "record": false are skipped. Each entry is matched to the enabled plugin that
    observes that satellite (by name, or by NORAD number through the plugin's TLE file), and
    only to a target that is switched on (its `enabled_setting`, as for the local source).
    A malformed entry (a missing key, "start_unix": "bad") is skipped with a warning; the rest
    of the plan is still used.

    When a plan cannot be worked out at all, a source says so instead of returning a short plan:
    `errors` (the whole plan is unusable, e.g. the plan file cannot be read) and
    `failed_plugins` (plugin name -> reason, e.g. predict failed for that plugin). The scheduler
    then keeps the existing jobs instead of replacing them with an incomplete plan.
    Today the plan is read from a JSON file; the MQTT step only has to call
    ExternalPlanSource(entries=...) with what it receives.

Inputs:
    The enabled plugins with their resolved settings, a time window, and either predict + TLE
    files (local) or a list of plan entries (external).

Example:
    source = LocalPlanSource(station, log)
    events = source.events(enabled_plugins, window_start, window_end)
"""
from __future__ import annotations

import json
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from station.config import StationConfig
from station.log import StationLog
from station.models import Event, describe_time
from station.plugin import Plugin, TargetSpec
from station.predict import PredictError, passes_between
from station.tle import plugin_tle_path, read_tle_entries, write_plugin_tle


@dataclass
class EnabledPlugin:
    """A plugin that is switched on, with the values of its settings."""

    plugin: Plugin
    settings: dict[str, Any]


SunElevationFunction = Callable[[int], "float | None"]


class PlanSource(ABC):
    """Anything that can say which observations should happen between two times."""

    name = "base"

    @property
    def errors(self) -> list[str]:
        """Problems that make the whole plan of the last events() call unusable."""
        return self.__dict__.setdefault("_errors", [])

    @property
    def failed_plugins(self) -> dict[str, str]:
        """Plugins whose part of the last plan could not be worked out: {name: reason}."""
        return self.__dict__.setdefault("_failed_plugins", {})

    def clear_problems(self) -> None:
        """Forget the problems of an earlier events() call."""
        self.errors.clear()
        self.failed_plugins.clear()

    @abstractmethod
    def events(self, enabled_plugins: list[EnabledPlugin], window_start: int,
               window_end: int) -> list[Event]:
        """Return candidate events. Clashes are resolved later by station/clashes.py."""


def make_event(enabled: EnabledPlugin, target: TargetSpec | None, satellite: str, start_unix: int,
               end_unix: int, max_elevation: int, source: str) -> Event:
    """Fill in an Event with the plugin's scheduling facts (priority, devices, memory)."""
    plugin = enabled.plugin
    return Event(
        plugin_name=plugin.name,
        target_type=target.type if target else "satellite_pass",
        target_name=satellite,
        start_unix=start_unix,
        end_unix=end_unix,
        max_elevation=max_elevation,
        priority=plugin.priority,
        devices=list(plugin.devices),
        memory_mb=plugin.memory_mb,
        process_minutes=plugin.process_minutes,
        source=source,
    )


def target_is_switched_on(target: TargetSpec, settings: dict[str, Any]) -> bool:
    """A target with `enabled_setting` only counts when that bool setting is true."""
    if not target.enabled_setting:
        return True
    return bool(settings.get(target.enabled_setting, False))


class LocalPlanSource(PlanSource):
    """Predict passes on the station with `predict` and the downloaded TLE files."""

    name = "local"

    def __init__(self, station: StationConfig, log: StationLog, tle_output_dir: Path | None = None,
                 predict_command: str = "predict",
                 sun_elevation: SunElevationFunction | None = None) -> None:
        self.station = station
        self.log = log
        # a dry run writes its TLE copies to a throw-away folder instead of tmp/
        self.tle_output_dir = tle_output_dir or station.tmp_dir
        self.predict_command = predict_command
        self.sun_elevation = sun_elevation or (lambda unix_time: station_sun_elevation(station, unix_time, log))

    def events(self, enabled_plugins: list[EnabledPlugin], window_start: int,
               window_end: int) -> list[Event]:
        self.clear_problems()
        all_events: list[Event] = []
        for enabled in enabled_plugins:
            all_events.extend(self.plugin_events(enabled, window_start, window_end))
        return all_events

    def plugin_events(self, enabled: EnabledPlugin, window_start: int, window_end: int) -> list[Event]:
        """Predict and filter the passes for one plugin."""
        plugin = enabled.plugin
        tle_path = write_plugin_tle(plugin, self.station.tmp_dir, self.tle_output_dir, self.log)
        if tle_path is None:
            self.failed_plugins[plugin.name] = "no orbit data (TLE) at all"
            return []
        tle_entries = read_tle_entries(tle_path)

        events: list[Event] = []
        for target in plugin.targets:
            if not target_is_switched_on(target, enabled.settings):
                self.log.info(f"{plugin.name}: {', '.join(target.satellites)} switched off by setting '{target.enabled_setting}'")
                continue
            for satellite in target.satellites:
                if satellite not in tle_entries:
                    continue
                for event in self.satellite_events(enabled, target, satellite, tle_path, window_start, window_end):
                    event.norad_id = tle_entries[satellite].norad_id
                    events.append(event)
        return events

    def satellite_events(self, enabled: EnabledPlugin, target: TargetSpec, satellite: str,
                         tle_path: Path, window_start: int, window_end: int) -> list[Event]:
        """Passes of one satellite that pass the elevation and sun filters."""
        events: list[Event] = []
        try:
            predicted_passes = list(passes_between(tle_path, satellite, window_start, window_end, self.predict_command))
        except PredictError as error:
            self.log.error(f"{enabled.plugin.name}: {error}")
            self.failed_plugins[enabled.plugin.name] = f"predict failed for {satellite}: {error}"
            return events

        for predicted in predicted_passes:
            if not self.elevation_is_high_enough(enabled, satellite, predicted.start_unix, predicted.max_elevation):
                continue
            if not self.sun_is_high_enough(enabled, satellite, predicted.start_unix):
                continue
            event = make_event(enabled, target, satellite, predicted.start_unix, predicted.end_unix,
                               predicted.max_elevation, self.name)
            event.start_azimuth = predicted.start_azimuth
            event.azimuth_at_max = predicted.azimuth_at_max
            event.tle_file = str(tle_path)
            events.append(event)
        return events

    def elevation_is_high_enough(self, enabled: EnabledPlugin, satellite: str, start_unix: int,
                                 max_elevation: int) -> bool:
        minimum = enabled.settings.get("min_elevation")
        if minimum is None or max_elevation >= minimum:
            return True
        self.log.debug(f"{enabled.plugin.name}: skipping {satellite} at {describe_time(start_unix)} - "
                       f"highest point {max_elevation} deg is below min_elevation {minimum}")
        return False

    def sun_is_high_enough(self, enabled: EnabledPlugin, satellite: str, start_unix: int) -> bool:
        minimum = enabled.settings.get("schedule_sun_min_elevation")
        if minimum is None:
            return True
        sun_elevation = self.sun_elevation(start_unix)
        if sun_elevation is None or sun_elevation >= minimum:
            return True
        self.log.info(f"{enabled.plugin.name}: not scheduling {satellite} at {describe_time(start_unix)} - "
                      f"sun elevation {sun_elevation:g} is below schedule_sun_min_elevation {minimum}")
        return False


def station_sun_elevation(station: StationConfig, unix_time: int, log: StationLog) -> float | None:
    """Sun elevation in degrees from scripts/tools/sun.py (the script the classic system uses).

    Returns None when it cannot be worked out; the pass is then scheduled anyway, because a
    missed picture is worse than a dark one.
    """
    sun_script = station.scripts_dir / "tools" / "sun.py"
    try:
        completed = subprocess.run(["python3", str(sun_script), str(unix_time)], capture_output=True,
                                   text=True, timeout=60)
        return float(completed.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        log.warn(f"could not work out the sun elevation with {sun_script}; scheduling regardless")
        return None


class ExternalPlanSource(PlanSource):
    """A plan made elsewhere (Home Assistant). Entries come from a JSON file or are handed over."""

    name = "external"
    REQUIRED_KEYS = ("name", "start_unix", "end_unix")

    def __init__(self, station: StationConfig, log: StationLog, plan_file: Path | None = None,
                 entries: list[dict[str, Any]] | None = None) -> None:
        self.station = station
        self.log = log
        self.plan_file = plan_file
        self.entries = entries

    def load_entries(self) -> list[dict[str, Any]]:
        """The plan entries, from the constructor or from the JSON file."""
        if self.entries is not None:
            return self.entries
        if self.plan_file is None:
            self.errors.append("external plan source chosen but no plan file given (--plan-file or external_plan_file)")
            self.log.error(self.errors[-1])
            return []
        try:
            data = json.loads(self.plan_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self.errors.append(f"{self.plan_file}: cannot read the external plan ({error})")
            self.log.error(self.errors[-1])
            return []
        if not isinstance(data, list):
            self.errors.append(f"{self.plan_file}: the external plan must be a JSON list of entries")
            self.log.error(self.errors[-1])
            return []
        return data

    def events(self, enabled_plugins: list[EnabledPlugin], window_start: int,
               window_end: int) -> list[Event]:
        self.clear_problems()
        events: list[Event] = []
        for index, entry in enumerate(self.load_entries()):
            try:
                event = self.entry_to_event(index, entry, enabled_plugins, window_start, window_end)
            except (ValueError, TypeError) as error:
                # e.g. "start_unix": "bad" or "norad": null - skip this entry, keep the others
                self.log.warn(f"external plan entry {index}: a value is not usable ({error}) - skipped")
                continue
            if event is not None:
                events.append(event)
        return events

    def entry_to_event(self, index: int, entry: Any, enabled_plugins: list[EnabledPlugin],
                       window_start: int, window_end: int) -> Event | None:
        """Check one plan entry and turn it into an Event for the plugin that handles it."""
        if not isinstance(entry, dict) or any(key not in entry for key in self.REQUIRED_KEYS):
            self.log.warn(f"external plan entry {index}: needs at least {', '.join(self.REQUIRED_KEYS)} - skipped")
            return None
        if not entry.get("record", True):
            return None
        start_unix, end_unix = int(entry["start_unix"]), int(entry["end_unix"])
        if start_unix < window_start or end_unix > window_end or end_unix <= start_unix:
            self.log.debug(f"external plan entry {index} ({entry['name']}) is outside the window - skipped")
            return None

        max_elevation = int(entry.get("max_elevation") or 0)
        norad_id = None if entry.get("norad") is None else int(entry["norad"])
        match = self.find_plugin(entry, enabled_plugins)
        if match is None:
            self.log.warn(f"external plan entry {index}: no enabled plugin observes '{entry['name']}' - skipped")
            return None
        enabled, target, satellite = match
        event = make_event(enabled, target, satellite, start_unix, end_unix, max_elevation, self.name)
        event.norad_id = norad_id
        tle_path = plugin_tle_path(enabled.plugin, self.station.tmp_dir)
        event.tle_file = str(tle_path) if tle_path.exists() else ""
        return event

    def find_plugin(self, entry: dict[str, Any],
                    enabled_plugins: list[EnabledPlugin]) -> tuple[EnabledPlugin, TargetSpec, str] | None:
        """Highest-priority plugin whose targets include this satellite (by name, then NORAD)."""
        ordered = sorted(enabled_plugins, key=lambda enabled: -enabled.plugin.priority)
        switched_off = []
        for enabled in ordered:
            for target in enabled.plugin.targets:
                if entry["name"] not in target.satellites:
                    continue
                if target_is_switched_on(target, enabled.settings):
                    return enabled, target, entry["name"]
                switched_off.append(f"{enabled.plugin.name} (setting '{target.enabled_setting}' is off)")
        norad = entry.get("norad")
        if norad is not None:
            norad_id = int(norad)
            for enabled in ordered:
                tle_entries = read_tle_entries(plugin_tle_path(enabled.plugin, self.station.tmp_dir))
                for target in enabled.plugin.targets:
                    for satellite in target.satellites:
                        known = tle_entries.get(satellite)
                        if known is None or known.norad_id != norad_id:
                            continue
                        if target_is_switched_on(target, enabled.settings):
                            return enabled, target, satellite
                        switched_off.append(f"{enabled.plugin.name} (setting '{target.enabled_setting}' is off)")
        if switched_off:
            self.log.info(f"external plan: '{entry['name']}' is switched off in {', '.join(sorted(set(switched_off)))} - skipped")
        return None
