"""Work out the value of every plugin setting, and turn settings into environment variables.

What it does:
    A setting's value comes from the first place that has one:
        1. config/plugins.yml   plugins: <name>: settings: <setting>: value
        2. the station settings file (~/.noaa-v2.conf), when the setting names a `station_config`
           variable - this is how the meteor-lrpt plugin follows the classic METEOR settings
        3. the `default` in plugin.yaml
    Values from config/plugins.yml must fit the setting (type, min/max, choices) or loading
    stops with an error naming the file. A bad value in the station settings file only gives a
    warning and the default is used, because that file belongs to the classic system.

Inputs:
    A Plugin, its overrides from config/plugins.yml and the station settings values.

Example:
    values, warnings = resolve_settings(plugin, {"gain": 40.2}, station.values, plugins_yml_path)
    environment = settings_environment(values)   # {"SETTING_GAIN": "40.2", ...}
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from station.config import parse_bool
from station.plugin import Plugin, PluginError, SettingSpec, describe_bad_value


def resolve_settings(plugin: Plugin, overrides: dict[str, Any], station_values: dict[str, str],
                     plugins_yml_path: Path) -> tuple[dict[str, Any], list[str]]:
    """Return ({setting name: value}, [warnings]) for one plugin."""
    values: dict[str, Any] = {}
    warnings: list[str] = []

    for name in overrides:
        if name not in plugin.settings:
            raise PluginError(f"{plugins_yml_path}: field 'plugins.{plugin.name}.settings.{name}': "
                              f"plugin '{plugin.name}' has no setting called '{name}'")

    for name, spec in plugin.settings.items():
        if name in overrides:
            values[name] = value_from_override(plugin, spec, overrides[name], plugins_yml_path)
            continue
        station_value, warning = value_from_station(spec, station_values)
        if warning:
            warnings.append(f"{plugin.name}: {warning}")
        values[name] = spec.default if station_value is None else station_value
    return values, warnings


def value_from_override(plugin: Plugin, spec: SettingSpec, raw_value: Any, plugins_yml_path: Path) -> Any:
    """Check a value from config/plugins.yml; a whole number is accepted for a float setting."""
    value = raw_value
    if spec.type == "float" and isinstance(raw_value, int) and not isinstance(raw_value, bool):
        value = float(raw_value)
    problem = describe_bad_value(spec, value)
    if problem:
        raise PluginError(f"{plugins_yml_path}: field 'plugins.{plugin.name}.settings.{spec.name}': {problem}")
    return value


def value_from_station(spec: SettingSpec, station_values: dict[str, str]) -> tuple[Any, str]:
    """Read a setting from the station settings file. Returns (value or None, warning or '')."""
    if not spec.station_config or spec.station_config not in station_values:
        return None, ""
    text = station_values[spec.station_config]
    try:
        value = convert_text(spec, text)
    except ValueError as error:
        return None, f"{spec.station_config}='{text}' does not fit setting '{spec.name}' ({error}); using {spec.default}"
    problem = describe_bad_value(spec, value)
    if problem:
        return None, f"{spec.station_config}='{text}' does not fit setting '{spec.name}' ({problem}); using {spec.default}"
    return value, ""


def convert_text(spec: SettingSpec, text: str) -> Any:
    """Turn the text of a shell variable into the setting's type."""
    if spec.type == "bool":
        return parse_bool(text)
    if spec.type == "int":
        return int(text)
    if spec.type == "float":
        return float(text)
    return text


def environment_name(setting_name: str) -> str:
    """gain -> SETTING_GAIN, sun_min_elevation -> SETTING_SUN_MIN_ELEVATION."""
    return "SETTING_" + setting_name.upper()


def format_for_environment(value: Any) -> str:
    """Booleans become 'true'/'false' (what shell scripts compare with), numbers plain text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def settings_environment(values: dict[str, Any]) -> dict[str, str]:
    """One SETTING_<NAME> environment variable per setting."""
    return {environment_name(name): format_for_environment(value) for name, value in values.items()}
