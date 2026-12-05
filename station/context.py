"""Everything a CLI command needs, loaded once: station settings, log, plugins and their settings.

What it does:
    Reads the station settings, opens the log, loads all plugin folders and works out which
    plugins are enabled (config/plugins.yml `enabled`, else plugin.yaml `enabled_by_default`)
    and the value of each of their settings.

Inputs:
    Optional path of the station settings file and of the plugins folder (for tests and debugging).

Example:
    context = load_context()
    for enabled in context.enabled_plugins():
        print(enabled.plugin.name, enabled.settings)
"""
from __future__ import annotations

from dataclasses import dataclass, field

from station.config import StationConfig, load_station_config
from station.log import StationLog
from station.plan_sources import EnabledPlugin
from station.plugin import Plugin, load_all_plugins
from station.plugin_settings import resolve_settings


@dataclass
class StationContext:
    station: StationConfig
    log: StationLog
    plugins: list[Plugin]
    plugin_errors: list[str] = field(default_factory=list)

    def plugin_named(self, name: str) -> Plugin | None:
        for plugin in self.plugins:
            if plugin.name == name:
                return plugin
        return None

    def is_enabled(self, plugin: Plugin) -> bool:
        override = self.station.plugins_file.plugins.get(plugin.name)
        if override is not None and override.enabled is not None:
            return override.enabled
        return plugin.enabled_by_default

    def settings_for(self, plugin: Plugin) -> dict:
        """Setting values for one plugin; warnings about station values go to the log."""
        override = self.station.plugins_file.plugins.get(plugin.name)
        overrides = override.settings if override else {}
        values, warnings = resolve_settings(plugin, overrides, self.station.values,
                                            self.station.plugins_file.path)
        for warning in warnings:
            self.log.warn(warning)
        return values

    def enabled_plugins(self) -> list[EnabledPlugin]:
        return [EnabledPlugin(plugin, self.settings_for(plugin))
                for plugin in self.plugins if self.is_enabled(plugin)]


def load_context(conf_path: str | None = None, plugins_dir: str | None = None,
                 echo: bool = True) -> StationContext:
    station = load_station_config(conf_path, plugins_dir)
    log = StationLog(station.log_file, station.log_level, "station", echo)
    plugins, errors = load_all_plugins(station.plugins_dir)
    for error in errors:
        log.error(f"plugin not loaded: {error}")
    unknown = [name for name in station.plugins_file.plugins if name not in {p.name for p in plugins}]
    for name in unknown:
        log.warn(f"{station.plugins_file.path}: there is no plugin called '{name}'")
    return StationContext(station, log, plugins, errors)
