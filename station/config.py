"""Station configuration for the plugin core.

What it does:
    Reads the station's shell-style settings file (~/.noaa-v2.conf, written by the installer
    from config/settings.yml) and the optional plugin overrides file (config/plugins.yml), and
    turns them into one StationConfig object with plain, well-named fields.

Inputs:
    STATION_CONF environment variable (optional): path of the settings file to read instead of
    ~/.noaa-v2.conf. The tests use it to point at a throw-away station.

Example:
    from station.config import load_station_config
    station = load_station_config()
    print(station.noaa_home, station.db_file, station.plugins_file.memory_budget_mb)
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONF_PATH = "~/.noaa-v2.conf"

# A 512 MB Pi Zero 2 W has roughly 400 MB free once the system and web server run. Leaving
# about 100 MB of that untouched keeps the board out of swap when two jobs overlap.
DEFAULT_MEMORY_BUDGET_MB = 300

# Two jobs that share a device are kept at least this far apart. `at` starts a job at the
# start of the minute (up to 59 s before the pass) and SatDump needs a few seconds to let go
# of the receiver, so a minute is not quite enough; two minutes is what the ISS recorder used.
DEFAULT_JOB_GAP_SECONDS = 120


class ConfigError(Exception):
    """Raised when a settings file is missing or has a bad value. The message names the file."""


@dataclass
class PluginOverride:
    """What config/plugins.yml says about one plugin."""

    enabled: bool | None = None
    settings: dict[str, Any] = field(default_factory=dict)


@dataclass
class PluginsFile:
    """The contents of config/plugins.yml (all optional; a missing file means defaults)."""

    path: Path
    memory_budget_mb: int = DEFAULT_MEMORY_BUDGET_MB
    job_gap_seconds: int = DEFAULT_JOB_GAP_SECONDS
    plan_source: str = "local"
    external_plan_file: str = ""
    plugins: dict[str, PluginOverride] = field(default_factory=dict)


@dataclass
class StationConfig:
    """Everything the core needs to know about this station."""

    conf_path: Path
    values: dict[str, str]
    noaa_home: Path
    db_file: Path
    image_output: Path
    audio_output: Path
    ramfs_audio: Path
    log_file: Path
    log_level: str
    latitude: str
    longitude: str
    altitude: str
    days_to_schedule: int
    disable_at_mail: bool
    plugins_dir: Path
    plugins_file: PluginsFile

    @property
    def state_dir(self) -> Path:
        """Folder for the core's own bookkeeping (job records, locks). Never shared."""
        return self.noaa_home / "tmp" / "station"

    @property
    def tmp_dir(self) -> Path:
        """The repo's tmp folder, where the downloaded TLE files live."""
        return self.noaa_home / "tmp"

    @property
    def scripts_dir(self) -> Path:
        return self.noaa_home / "scripts"


def parse_conf_file(conf_path: Path) -> dict[str, str]:
    """Read KEY=VALUE lines from a shell settings file such as ~/.noaa-v2.conf.

    Only simple assignments are understood (that is all the installer writes). Surrounding
    single or double quotes are removed. Comments and blank lines are skipped.
    """
    values: dict[str, str] = {}
    try:
        text = conf_path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"{conf_path}: cannot read the station settings file ({error})") from error

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        values[key] = strip_quotes(value.strip())
    return values


def strip_quotes(value: str) -> str:
    """Remove one pair of matching quotes around a value, if present."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_bool(value: Any) -> bool:
    """Turn a settings value into True/False.

    Accepts real booleans and the strings the installer writes: true/false, yes/no, 1/0, and
    "-T"/"" (how bias-tee settings are written for rtl_fm).
    """
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "yes", "on", "1", "-t"):
        return True
    if text in ("false", "no", "off", "0", ""):
        return False
    raise ValueError(f"'{value}' is not true or false")


def load_station_config(conf_path: str | None = None,
                        plugins_dir: str | None = None) -> StationConfig:
    """Build the StationConfig from ~/.noaa-v2.conf (or STATION_CONF / conf_path)."""
    chosen_path = conf_path or os.environ.get("STATION_CONF") or DEFAULT_CONF_PATH
    path = Path(chosen_path).expanduser()
    values = parse_conf_file(path)

    noaa_home = Path(required_value(values, "NOAA_HOME", path)).expanduser()
    meteor_audio = Path(values.get("METEOR_AUDIO_OUTPUT", "/srv/audio/meteor"))
    # Older installs have no AUDIO_OUTPUT line; the METEOR folder sits inside it.
    audio_output = Path(values.get("AUDIO_OUTPUT") or str(meteor_audio.parent))

    chosen_plugins_dir = Path(plugins_dir) if plugins_dir else noaa_home / "plugins"
    plugins_file = load_plugins_file(noaa_home / "config" / "plugins.yml")

    return StationConfig(
        conf_path=path,
        values=values,
        noaa_home=noaa_home,
        db_file=Path(values.get("DB_FILE", str(noaa_home / "db" / "panel.db"))),
        image_output=Path(values.get("IMAGE_OUTPUT", "/srv/images")),
        audio_output=audio_output,
        ramfs_audio=Path(values.get("RAMFS_AUDIO", "/var/ramfs")),
        log_file=Path(values.get("NOAA_LOG", "/var/log/raspberry-noaa-v2/output.log")),
        log_level=values.get("LOG_LEVEL", "INFO") or "INFO",
        latitude=values.get("LAT", ""),
        longitude=values.get("LON", ""),
        altitude=values.get("ALT", "0"),
        days_to_schedule=int_value(values, "DAYS_TO_SCHEDULE_PASSES", 2, path),
        disable_at_mail=parse_bool(values.get("DISABLE_AT_MAIL", "false")),
        plugins_dir=chosen_plugins_dir,
        plugins_file=plugins_file,
    )


def required_value(values: dict[str, str], key: str, path: Path) -> str:
    """Return a setting that must be present, or explain which one is missing."""
    value = values.get(key, "")
    if not value:
        raise ConfigError(f"{path}: {key} is not set (re-run ./install_and_upgrade.sh)")
    return value


def int_value(values: dict[str, str], key: str, default: int, path: Path) -> int:
    """Return a whole-number setting, or the default when it is missing."""
    text = values.get(key, "")
    if text == "":
        return default
    try:
        return int(text)
    except ValueError as error:
        raise ConfigError(f"{path}: {key} must be a whole number, not '{text}'") from error


def load_plugins_file(path: Path) -> PluginsFile:
    """Read config/plugins.yml. A missing file is fine: every plugin then uses its defaults."""
    plugins_file = PluginsFile(path=path)
    if not path.exists():
        return plugins_file

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f"{path}: cannot read the file ({error})") from error
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the file must be a mapping (key: value lines)")

    known_keys = {"memory_budget_mb", "job_gap_seconds", "plan_source", "external_plan_file", "plugins"}
    for key in data:
        if key not in known_keys:
            raise ConfigError(f"{path}: field '{key}': unknown field (known: {', '.join(sorted(known_keys))})")

    plugins_file.memory_budget_mb = positive_int(data, "memory_budget_mb", DEFAULT_MEMORY_BUDGET_MB, path)
    plugins_file.job_gap_seconds = positive_int(data, "job_gap_seconds", DEFAULT_JOB_GAP_SECONDS, path)
    plugins_file.plan_source = str(data.get("plan_source", "local"))
    if plugins_file.plan_source not in ("local", "external"):
        raise ConfigError(f"{path}: field 'plan_source': must be 'local' or 'external'")
    plugins_file.external_plan_file = str(data.get("external_plan_file", "") or "")
    plugins_file.plugins = parse_plugin_overrides(data.get("plugins") or {}, path)
    return plugins_file


def positive_int(data: dict[str, Any], key: str, default: int, path: Path) -> int:
    """Read an optional whole number that must not be negative."""
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"{path}: field '{key}': must be a whole number of 0 or more")
    return value


def parse_plugin_overrides(section: Any, path: Path) -> dict[str, PluginOverride]:
    """Read the `plugins:` section: one entry per plugin with `enabled` and `settings`."""
    if not isinstance(section, dict):
        raise ConfigError(f"{path}: field 'plugins': must be a mapping of plugin name to options")

    overrides: dict[str, PluginOverride] = {}
    for plugin_name, entry in section.items():
        entry = entry or {}
        field_name = f"plugins.{plugin_name}"
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: field '{field_name}': must be a mapping with 'enabled' and/or 'settings'")
        for key in entry:
            if key not in ("enabled", "settings"):
                raise ConfigError(f"{path}: field '{field_name}.{key}': unknown field (use 'enabled' or 'settings')")
        enabled = entry.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise ConfigError(f"{path}: field '{field_name}.enabled': must be true or false")
        settings = entry.get("settings") or {}
        if not isinstance(settings, dict):
            raise ConfigError(f"{path}: field '{field_name}.settings': must be a mapping of setting name to value")
        overrides[str(plugin_name)] = PluginOverride(enabled=enabled, settings=dict(settings))
    return overrides
