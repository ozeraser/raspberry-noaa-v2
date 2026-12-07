"""Load and check plugin folders (plugins/<name>/plugin.yaml plus up to three step programs).

What it does:
    Reads each plugin.yaml, checks every field, and returns Plugin objects. Any problem is
    reported as a PluginError whose message names the file and the field, for example:
        plugins/iss/plugin.yaml: field 'settings.gain.default': must be a number, not 'high'

Inputs:
    The plugins folder (normally ~/raspberry-noaa-v2/plugins).

Example:
    plugins, errors = load_all_plugins(Path("plugins"))
    for plugin in plugins:
        print(plugin.name, plugin.devices, plugin.memory_mb)
    for error in errors:
        print(error)
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

STEP_NAMES = ("prepare", "acquire", "process")
SETTING_TYPES = ("int", "float", "bool", "choice", "text")
TLE_SOURCES = ("weather", "amateur")
IMPLEMENTED_TARGET_TYPES = ("satellite_pass",)
# Designed for, documented in docs/plugins.md, but not worked out yet.
PLANNED_TARGET_TYPES = ("fixed_time", "sky_target")
WORK_DIR_CHOICES = ("ram", "disk")

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
SETTING_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
DEVICE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")

TOP_LEVEL_FIELDS = {
    "name", "description", "enabled_by_default", "targets", "devices", "settings",
    "memory_mb", "priority", "process_minutes", "process_nice", "work_dir",
    "ram_min_free_mb", "raw_data",
}


class PluginError(Exception):
    """A problem in a plugin folder. The message always starts with the file name."""


@dataclass
class SettingSpec:
    """One user-adjustable setting of a plugin (what Home Assistant will offer later)."""

    name: str
    type: str
    default: Any
    description: str
    minimum: float | None = None
    maximum: float | None = None
    choices: list[str] = field(default_factory=list)
    station_config: str = ""


@dataclass
class TargetSpec:
    """One block of the plugin's `targets` list: what to observe and how to find when."""

    type: str
    satellites: list[str] = field(default_factory=list)
    tle_source: str = ""
    enabled_setting: str = ""


@dataclass
class RawDataSpec:
    """Where the plugin's raw recordings are kept and which files the retention limits cover."""

    folder: str
    patterns: list[str]


@dataclass
class Plugin:
    """A loaded and checked plugin."""

    name: str
    description: str
    folder: Path
    yaml_path: Path
    targets: list[TargetSpec]
    devices: list[str]
    settings: dict[str, SettingSpec]
    memory_mb: int
    priority: int
    process_minutes: int = 10
    process_nice: int = 0
    work_dir: str = "disk"
    ram_min_free_mb: int = 10
    raw_data: RawDataSpec | None = None
    enabled_by_default: bool = True

    def step_path(self, step_name: str) -> Path | None:
        """Path of the program for a step, or None when the plugin has no such step."""
        path = self.folder / step_name
        return path if path.exists() else None


def load_all_plugins(plugins_dir: Path) -> tuple[list[Plugin], list[str]]:
    """Load every plugin folder. Broken plugins are reported, the others still load."""
    plugins: list[Plugin] = []
    errors: list[str] = []
    if not plugins_dir.is_dir():
        return plugins, [f"{plugins_dir}: the plugins folder does not exist"]

    for folder in sorted(plugins_dir.iterdir()):
        if not folder.is_dir() or folder.name.startswith((".", "_")):
            continue
        try:
            plugins.append(load_plugin(folder))
        except PluginError as error:
            errors.append(str(error))
    return plugins, errors


def load_plugin(folder: Path) -> Plugin:
    """Load and check one plugin folder."""
    yaml_path = folder / "plugin.yaml"
    data = read_yaml_mapping(yaml_path)
    checker = FieldChecker(yaml_path)

    for key in data:
        if key not in TOP_LEVEL_FIELDS:
            checker.fail(key, f"unknown field (known fields: {', '.join(sorted(TOP_LEVEL_FIELDS))})")

    name = checker.text(data, "name", required=True)
    if not NAME_PATTERN.match(name):
        checker.fail("name", "use lower-case letters, digits and '-', starting with a letter")
    if name != folder.name:
        checker.fail("name", f"must match the folder name '{folder.name}'")

    settings = parse_settings(data.get("settings", {}), checker)
    plugin = Plugin(
        name=name,
        description=checker.text(data, "description", required=True),
        folder=folder,
        yaml_path=yaml_path,
        targets=parse_targets(data.get("targets"), settings, checker),
        devices=parse_devices(data.get("devices"), checker),
        settings=settings,
        memory_mb=checker.integer(data, "memory_mb", required=True, minimum=1),
        priority=checker.integer(data, "priority", required=True),
        process_minutes=checker.integer(data, "process_minutes", default=10, minimum=0),
        process_nice=checker.integer(data, "process_nice", default=0, minimum=0, maximum=19),
        work_dir=checker.choice(data, "work_dir", WORK_DIR_CHOICES, default="disk"),
        ram_min_free_mb=checker.integer(data, "ram_min_free_mb", default=10, minimum=0),
        raw_data=parse_raw_data(data.get("raw_data"), checker),
        enabled_by_default=checker.boolean(data, "enabled_by_default", default=True),
    )
    check_step_programs(plugin, checker)
    return plugin


def read_yaml_mapping(yaml_path: Path) -> dict[str, Any]:
    """Read a YAML file that must hold a mapping."""
    if not yaml_path.exists():
        raise PluginError(f"{yaml_path}: file is missing (every plugin folder needs a plugin.yaml)")
    try:
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise PluginError(f"{yaml_path}: not valid YAML ({error})") from error
    if not isinstance(data, dict):
        raise PluginError(f"{yaml_path}: must be a mapping of field: value")
    return data


class FieldChecker:
    """Small helpers that read one field and raise a PluginError naming file and field."""

    def __init__(self, yaml_path: Path) -> None:
        self.yaml_path = yaml_path

    def fail(self, field_name: str, problem: str) -> None:
        raise PluginError(f"{self.yaml_path}: field '{field_name}': {problem}")

    def text(self, data: dict, key: str, required: bool = False, default: str = "",
             prefix: str = "") -> str:
        if key not in data:
            if required:
                self.fail(prefix + key, "is required")
            return default
        value = data[key]
        if not isinstance(value, str) or (required and not value.strip()):
            self.fail(prefix + key, "must be a non-empty piece of text")
        return value

    def integer(self, data: dict, key: str, required: bool = False, default: int = 0,
                minimum: int | None = None, maximum: int | None = None, prefix: str = "") -> int:
        if key not in data:
            if required:
                self.fail(prefix + key, "is required")
            return default
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, int):
            self.fail(prefix + key, f"must be a whole number, not '{value}'")
        if minimum is not None and value < minimum:
            self.fail(prefix + key, f"must be {minimum} or more")
        if maximum is not None and value > maximum:
            self.fail(prefix + key, f"must be {maximum} or less")
        return value

    def boolean(self, data: dict, key: str, default: bool, prefix: str = "") -> bool:
        if key not in data:
            return default
        value = data[key]
        if not isinstance(value, bool):
            self.fail(prefix + key, "must be true or false")
        return value

    def choice(self, data: dict, key: str, choices: tuple[str, ...], default: str,
               prefix: str = "") -> str:
        value = data.get(key, default)
        if value not in choices:
            self.fail(prefix + key, f"must be one of: {', '.join(choices)}")
        return value

    def text_list(self, data: dict, key: str, prefix: str = "", required: bool = True) -> list[str]:
        value = data.get(key)
        if value is None and not required:
            return []
        if not isinstance(value, list) or not value:
            self.fail(prefix + key, "must be a non-empty list")
        for item in value:
            if not isinstance(item, str) or not item.strip():
                self.fail(prefix + key, f"every entry must be text, not '{item}'")
        return list(value)


def parse_targets(section: Any, settings: dict[str, SettingSpec],
                  checker: FieldChecker) -> list[TargetSpec]:
    """Read the `targets` list. Only satellite_pass is worked out today."""
    if not isinstance(section, list) or not section:
        checker.fail("targets", "must be a non-empty list of target blocks")
    targets = []
    for index, block in enumerate(section):
        prefix = f"targets[{index}]."
        if not isinstance(block, dict):
            checker.fail(f"targets[{index}]", "must be a mapping with at least 'type'")
        targets.append(parse_one_target(block, prefix, settings, checker))
    return targets


def parse_one_target(block: dict, prefix: str, settings: dict[str, SettingSpec],
                     checker: FieldChecker) -> TargetSpec:
    """Read one target block and check it fits its type."""
    target_type = checker.text(block, "type", required=True, prefix=prefix)
    if target_type in PLANNED_TARGET_TYPES:
        checker.fail(prefix + "type", f"'{target_type}' is planned but not supported yet (see docs/plugins.md)")
    if target_type not in IMPLEMENTED_TARGET_TYPES:
        all_types = IMPLEMENTED_TARGET_TYPES + PLANNED_TARGET_TYPES
        checker.fail(prefix + "type", f"unknown type '{target_type}' (known: {', '.join(all_types)})")

    for key in block:
        if key not in ("type", "satellites", "tle_source", "enabled_setting"):
            checker.fail(prefix + key, "unknown field for a satellite_pass target")
    target = TargetSpec(
        type=target_type,
        satellites=checker.text_list(block, "satellites", prefix=prefix),
        tle_source=checker.choice(block, "tle_source", TLE_SOURCES, default="", prefix=prefix),
        enabled_setting=checker.text(block, "enabled_setting", prefix=prefix),
    )
    if target.enabled_setting:
        spec = settings.get(target.enabled_setting)
        if spec is None or spec.type != "bool":
            checker.fail(prefix + "enabled_setting", f"'{target.enabled_setting}' must name a bool setting of this plugin")
    return target


def parse_devices(section: Any, checker: FieldChecker) -> list[str]:
    """Read the `devices` list (for example [sdr], later [mount, camera])."""
    if section is None:
        return []
    if not isinstance(section, list):
        checker.fail("devices", "must be a list, for example [sdr]")
    for device in section:
        if not isinstance(device, str) or not DEVICE_NAME_PATTERN.match(device):
            checker.fail("devices", f"'{device}' is not a valid device name (lower-case letters, digits, '-' or '_')")
    return list(section)


def parse_raw_data(section: Any, checker: FieldChecker) -> RawDataSpec | None:
    """Read the optional `raw_data` block (folder under the audio folder + file patterns)."""
    if section is None:
        return None
    if not isinstance(section, dict):
        checker.fail("raw_data", "must be a mapping with 'folder' and 'patterns'")
    folder = checker.text(section, "folder", required=True, prefix="raw_data.")
    if "/" in folder or folder in (".", ".."):
        checker.fail("raw_data.folder", "must be a single folder name such as 'meteor'")
    patterns = checker.text_list(section, "patterns", prefix="raw_data.")
    return RawDataSpec(folder=folder, patterns=patterns)


def parse_settings(section: Any, checker: FieldChecker) -> dict[str, SettingSpec]:
    """Read the `settings` mapping: name -> {type, default, description, ...}."""
    if section is None:
        return {}
    if not isinstance(section, dict):
        checker.fail("settings", "must be a mapping of setting name to its description")
    settings: dict[str, SettingSpec] = {}
    for name, entry in section.items():
        prefix = f"settings.{name}."
        if not isinstance(name, str) or not SETTING_NAME_PATTERN.match(name):
            checker.fail(f"settings.{name}", "use lower-case letters, digits and '_', starting with a letter")
        if not isinstance(entry, dict):
            checker.fail(f"settings.{name}", "must be a mapping with type, default and description")
        settings[name] = parse_one_setting(name, entry, prefix, checker)
    return settings


def parse_one_setting(name: str, entry: dict, prefix: str, checker: FieldChecker) -> SettingSpec:
    """Read and check one setting, including that its default fits its own limits."""
    for key in entry:
        if key not in ("type", "default", "description", "min", "max", "choices", "station_config"):
            checker.fail(prefix + key, "unknown field for a setting")
    setting_type = checker.choice(entry, "type", SETTING_TYPES, default="", prefix=prefix)
    if "default" not in entry:
        checker.fail(prefix + "default", "is required")
    spec = SettingSpec(
        name=name,
        type=setting_type,
        default=entry["default"],
        description=checker.text(entry, "description", required=True, prefix=prefix),
        station_config=checker.text(entry, "station_config", prefix=prefix),
    )
    read_setting_limits(spec, entry, prefix, checker)
    problem = describe_bad_value(spec, spec.default)
    if problem:
        checker.fail(prefix + "default", problem)
    return spec


def read_setting_limits(spec: SettingSpec, entry: dict, prefix: str, checker: FieldChecker) -> None:
    """Read min/max (numbers only) and choices (choice only)."""
    for key in ("min", "max"):
        if key not in entry:
            continue
        if spec.type not in ("int", "float"):
            checker.fail(prefix + key, f"only int and float settings can have '{key}'")
        value = entry[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            checker.fail(prefix + key, "must be a number")
        if key == "min":
            spec.minimum = value
        else:
            spec.maximum = value
    if spec.type == "choice":
        spec.choices = checker.text_list(entry, "choices", prefix=prefix)
    elif "choices" in entry:
        checker.fail(prefix + "choices", "only choice settings can have 'choices'")


def describe_bad_value(spec: SettingSpec, value: Any) -> str:
    """Return why a value does not fit a setting, or '' when it fits."""
    if spec.type == "bool" and not isinstance(value, bool):
        return f"must be true or false, not '{value}'"
    if spec.type == "int" and (isinstance(value, bool) or not isinstance(value, int)):
        return f"must be a whole number, not '{value}'"
    if spec.type == "float" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return f"must be a number, not '{value}'"
    if spec.type == "text" and not isinstance(value, str):
        return f"must be text, not '{value}'"
    if spec.type == "choice" and value not in spec.choices:
        return f"must be one of: {', '.join(spec.choices)} (not '{value}')"
    if spec.type in ("int", "float"):
        if spec.minimum is not None and value < spec.minimum:
            return f"must be {spec.minimum} or more (not {value})"
        if spec.maximum is not None and value > spec.maximum:
            return f"must be {spec.maximum} or less (not {value})"
    return ""


def check_step_programs(plugin: Plugin, checker: FieldChecker) -> None:
    """The acquire program is required; prepare and process are optional. All must be executable
    files (a folder called `acquire` is executable too, but cannot be run)."""
    if plugin.step_path("acquire") is None:
        raise PluginError(f"{plugin.folder}/acquire: file is missing (every plugin needs an acquire program)")
    for step_name in STEP_NAMES:
        path = plugin.step_path(step_name)
        if path is not None and not path.is_file():
            raise PluginError(f"{path}: is not a file (a step must be a program file)")
        if path is not None and not os.access(path, os.X_OK):
            raise PluginError(f"{path}: file is not executable (run: chmod +x {path})")
