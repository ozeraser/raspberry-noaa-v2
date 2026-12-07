"""TLE (orbit data) files for the plugins.

What it does:
    schedule.sh -t downloads Celestrak's "weather" and "amateur" TLE groups to
    $NOAA_HOME/tmp/weather.txt and $NOAA_HOME/tmp/amateur.txt. For each plugin this module
    copies just the satellites the plugin observes into $NOAA_HOME/tmp/<plugin>.tle, which is
    what predict, SatDump and MeteorDemod are then given.

    Why one small file per plugin: predict reads every satellite in the file it is given, and
    MeteorDemod looks a satellite up by name - a short, exact file avoids "METEOR-M 2" also
    matching "METEOR-M 2-2". Why in tmp/ and not deeper: predict overflows a fixed-size buffer
    on long paths (see the note in scripts/schedule.sh); the core also runs predict from inside
    that folder with a short relative file name for the same reason.

Inputs:
    The plugin's targets (satellite names + tle_source) and the downloaded TLE group files.

Example:
    tle_path = write_plugin_tle(plugin, station.tmp_dir, station.tmp_dir, log)
    entries = read_tle_entries(tle_path)
    entries["METEOR-M2 3"].norad_id   # 57166
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from station.files import write_file_atomically
from station.log import StationLog
from station.plugin import Plugin

TLE_GROUP_FILES = {"weather": "weather.txt", "amateur": "amateur.txt"}


@dataclass
class TleEntry:
    """One satellite's three TLE lines."""

    name: str
    line1: str
    line2: str

    @property
    def norad_id(self) -> int | None:
        """The catalogue number, columns 3-7 of line 1."""
        try:
            return int(self.line1[2:7])
        except ValueError:
            return None


def read_tle_entries(tle_path: Path) -> dict[str, TleEntry]:
    """Read a three-line TLE file into {satellite name: TleEntry}. Names are stripped of padding."""
    entries: dict[str, TleEntry] = {}
    if not tle_path.exists():
        return entries
    lines = [line.rstrip("\r\n").rstrip() for line in tle_path.read_text(encoding="latin-1").splitlines()]
    index = 0
    while index + 2 < len(lines):
        name, line1, line2 = lines[index], lines[index + 1], lines[index + 2]
        if line1.startswith("1 ") and line2.startswith("2 "):
            entries[name.strip()] = TleEntry(name.strip(), line1, line2)
            index += 3
        else:
            index += 1
    return entries


def plugin_satellites_by_source(plugin: Plugin) -> dict[str, list[str]]:
    """{tle_source: [satellite names]} for all satellite_pass targets of a plugin."""
    by_source: dict[str, list[str]] = {}
    for target in plugin.targets:
        if target.type != "satellite_pass":
            continue
        names = by_source.setdefault(target.tle_source, [])
        for satellite in target.satellites:
            if satellite not in names:
                names.append(satellite)
    return by_source


def plugin_tle_path(plugin: Plugin, output_dir: Path) -> Path:
    return output_dir / f"{plugin.name}.tle"


def write_plugin_tle(plugin: Plugin, tle_groups_dir: Path, output_dir: Path,
                     log: StationLog) -> Path | None:
    """Write <output_dir>/<plugin>.tle with the plugin's satellites.

    When none of them can be found (no download yet, or Celestrak was unreachable) the previous
    file is kept, so a station that was offline at the nightly refresh still has orbits.
    """
    output_path = plugin_tle_path(plugin, output_dir)
    found: list[TleEntry] = []
    for source, satellites in plugin_satellites_by_source(plugin).items():
        group_path = tle_groups_dir / TLE_GROUP_FILES[source]
        entries = read_tle_entries(group_path)
        for satellite in satellites:
            if satellite in entries:
                found.append(entries[satellite])
            else:
                log.warn(f"{plugin.name}: no orbit data for '{satellite}' in {group_path}")

    if not found:
        if output_path.exists():
            log.warn(f"{plugin.name}: keeping the previous orbit file {output_path}")
            return output_path
        log.error(f"{plugin.name}: no orbit data at all - run scripts/schedule.sh -t to download TLE files")
        return None

    output_dir.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{entry.name}\n{entry.line1}\n{entry.line2}\n" for entry in found)
    # replaced in one step: a job reading the file at that moment never sees half of it
    write_file_atomically(output_path, text, encoding="latin-1")
    return output_path
