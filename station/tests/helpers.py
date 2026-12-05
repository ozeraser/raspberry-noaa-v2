"""Shared test helpers: a throw-away station, fake tools on PATH, and small plugin builders.

What it does:
    TestStation builds a complete pretend station in a temporary folder:
        <tmp>/home/                    NOAA_HOME with config/, tmp/, db/panel.db, plugins/,
                                       station -> the real package, scripts/tools/prune_recordings.sh
                                       (the real one) and stand-ins for sun.py and the image scripts
        <tmp>/noaa-v2.conf             the station settings file (STATION_CONF points here)
        <tmp>/images, <tmp>/audio, <tmp>/ramfs, <tmp>/output.log, <tmp>/at (fake at spool)
    The database is created from the repo's real db_migrations/*.sql, in order.
    fake_tool_environment() puts station/tests/fake_tools first on PATH.

Inputs:
    None; each test makes its own TestStation and calls cleanup() (or uses it in setUp/tearDown).

Example:
    station = TestStation()
    station.add_plugin("toy", TOY_PLUGIN_YAML, {"acquire": TOY_ACQUIRE})
    context = station.context()
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from station.context import StationContext, load_context

TESTS_DIR = Path(__file__).resolve().parent
REPO_DIR = TESTS_DIR.parent.parent
FAKE_TOOLS_DIR = TESTS_DIR / "fake_tools"
FAKE_STATION_DIR = TESTS_DIR / "fake_station"

# A plain, small TLE set; the numbers only need to look right (predict is faked).
TEST_TLE_TEXT = textwrap.dedent("""\
    METEOR-M2 3             
    1 57166U 23091A   26338.50000000  .00000100  00000-0  60000-4 0  9991
    2 57166  98.7000 300.0000 0004000  90.0000 270.0000 14.24000000 70001
    METEOR-M2 4             
    1 59051U 24039A   26338.50000000  .00000100  00000-0  60000-4 0  9992
    2 59051  98.7000 120.0000 0004000  90.0000 270.0000 14.22000000 40001
    """)
TEST_AMATEUR_TLE_TEXT = textwrap.dedent("""\
    ISS (ZARYA)             
    1 25544U 98067A   26338.50000000  .00010000  00000-0  18000-3 0  9993
    2 25544  51.6400 200.0000 0005000 100.0000 260.0000 15.50000000500001
    """)


def apply_repo_migrations(db_path: Path) -> None:
    """Create the web panel database exactly as an install + update_database.sh would."""
    connection = sqlite3.connect(str(db_path))
    try:
        for sql_file in sorted((REPO_DIR / "db_migrations").glob("*.sql")):
            connection.executescript(sql_file.read_text())
        connection.commit()
    finally:
        connection.close()


class TestStation:
    """A pretend station in a temporary folder."""

    def __init__(self, link_repo_plugins: bool = False, extra_conf: dict[str, str] | None = None) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="station-test-"))
        self.home = self.root / "home"
        self.images = self.root / "images"
        self.audio = self.root / "audio"
        self.ramfs = self.root / "ramfs"
        self.log_file = self.root / "output.log"
        self.at_dir = self.root / "at"
        self.tools_log = self.root / "tools.log"
        self.conf_path = self.root / "noaa-v2.conf"
        self.db_path = self.home / "db" / "panel.db"
        self.build_folders(link_repo_plugins)
        self.write_conf(extra_conf or {})
        apply_repo_migrations(self.db_path)

    @property
    def plugins_dir(self) -> Path:
        return self.home / "plugins"

    def build_folders(self, link_repo_plugins: bool) -> None:
        for folder in (self.home / "config", self.home / "tmp", self.home / "db", self.images / "thumb",
                       self.audio, self.ramfs, self.home / "scripts" / "tools", self.at_dir):
            folder.mkdir(parents=True, exist_ok=True)
        (self.home / "station").symlink_to(REPO_DIR / "station")
        if link_repo_plugins:
            self.plugins_dir.symlink_to(REPO_DIR / "plugins")
        else:
            self.plugins_dir.mkdir()
        tools = self.home / "scripts" / "tools"
        (tools / "prune_recordings.sh").symlink_to(REPO_DIR / "scripts" / "tools" / "prune_recordings.sh")
        (tools / "sun.py").symlink_to(FAKE_STATION_DIR / "tools" / "sun.py")
        (self.home / "scripts" / "image_processors").symlink_to(FAKE_STATION_DIR / "image_processors")
        (self.home / "tmp" / "weather.txt").write_text(TEST_TLE_TEXT)
        (self.home / "tmp" / "amateur.txt").write_text(TEST_AMATEUR_TLE_TEXT)

    def write_conf(self, extra: dict[str, str]) -> None:
        values = {
            "TARGET_USER": "tester", "NOAA_HOME": str(self.home), "DB_FILE": str(self.db_path),
            "IMAGE_OUTPUT": str(self.images), "METEOR_AUDIO_OUTPUT": str(self.audio / "meteor"),
            "AUDIO_OUTPUT": str(self.audio), "RAMFS_AUDIO": str(self.ramfs), "NOAA_LOG": str(self.log_file),
            "LAT": "10.5", "LON": "20.25", "ALT": "0", "DAYS_TO_SCHEDULE_PASSES": "2", "LOG_LEVEL": "DEBUG",
            "DISABLE_AT_MAIL": "true",
        }
        values.update(extra)
        lines = [f"{key}={value}" for key, value in values.items()]
        self.conf_path.write_text("\n".join(lines) + "\n")

    def write_plugins_yml(self, text: str) -> None:
        (self.home / "config" / "plugins.yml").write_text(textwrap.dedent(text))

    def add_plugin(self, name: str, yaml_text: str, steps: dict[str, str] | None = None,
                   executable: bool = True) -> Path:
        folder = self.plugins_dir / name
        folder.mkdir(parents=True)
        (folder / "plugin.yaml").write_text(textwrap.dedent(yaml_text))
        for step_name, script in (steps or {}).items():
            path = folder / step_name
            path.write_text(textwrap.dedent(script))
            path.chmod(0o755 if executable else 0o644)
        return folder

    def context(self) -> StationContext:
        return load_context(str(self.conf_path), echo=False)

    def environment(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Environment for commands run as a subprocess (fake tools first on PATH)."""
        environment = dict(os.environ)
        environment.update(fake_tool_environment(self))
        environment["STATION_CONF"] = str(self.conf_path)
        environment["PYTHONPATH"] = str(REPO_DIR)
        environment.update(extra or {})
        return environment

    def query(self, sql: str, parameters: tuple = ()) -> list[dict[str, Any]]:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
        finally:
            connection.close()

    def execute(self, sql: str, parameters: tuple = ()) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(sql, parameters)
            connection.commit()
        finally:
            connection.close()

    def at_jobs(self) -> dict[str, dict[str, Any]]:
        state_file = self.at_dir / "jobs.json"
        if not state_file.exists():
            return {}
        return json.loads(state_file.read_text())["jobs"]

    def tool_calls(self, tool: str) -> list[dict[str, Any]]:
        if not self.tools_log.exists():
            return []
        calls = [json.loads(line) for line in self.tools_log.read_text().splitlines() if line.strip()]
        return [call for call in calls if call.get("tool") == tool]

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def fake_tool_environment(station: TestStation) -> dict[str, str]:
    return {
        "PATH": f"{FAKE_TOOLS_DIR}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_AT_DIR": str(station.at_dir),
        "FAKE_TOOLS_LOG": str(station.tools_log),
    }


class FakeToolsOnPath:
    """Context manager: put the fake tools on PATH (and their variables) for in-process tests."""

    def __init__(self, station: TestStation, extra: dict[str, str] | None = None) -> None:
        self.values = fake_tool_environment(station)
        self.values.update(extra or {})
        self.saved: dict[str, str | None] = {}

    def __enter__(self) -> "FakeToolsOnPath":
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exception_info: object) -> None:
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def write_predict_spec(station: TestStation, passes: dict[str, list[dict[str, int]]]) -> Path:
    spec_path = station.root / "passes.json"
    spec_path.write_text(json.dumps(passes))
    return spec_path


TOY_PLUGIN_YAML = """\
    name: toy
    description: A tiny plugin used by the tests.
    targets:
      - type: satellite_pass
        tle_source: weather
        satellites: ["METEOR-M2 3"]
    devices: [sdr]
    memory_mb: 50
    priority: 5
    raw_data:
      folder: toy
      patterns: ["*.raw"]
    settings:
      gain:
        type: float
        default: 10.5
        min: 0
        max: 50
        description: Receiver gain in dB.
      min_elevation:
        type: int
        default: 20
        description: Lowest pass to schedule.
      delete_raw_data:
        type: bool
        default: false
        description: Delete the raw recording after processing.
      raw_keep_days:
        type: int
        default: 0
        description: Days to keep raw recordings.
      raw_max_mb:
        type: int
        default: 0
        description: Most MB of raw recordings to keep.
    """

# acquire: dump the environment it was given and write one raw file
TOY_ACQUIRE = """\
    #!/bin/bash
    # Toy acquire step for tests: records its environment and writes one raw file.
    set -u
    env | sort > "$JOB_DIR/acquire.env"
    printf 'raw data' > "$WORK_DIR/$FILE_BASE.raw"
    python3 -m station.result_file --success --message "toy recorded ${ACQUIRE_SECONDS}s" --file "$WORK_DIR/$FILE_BASE.raw"
    """

# process: dump the environment and write one picture
TOY_PROCESS = """\
    #!/bin/bash
    # Toy process step for tests: records its environment and writes one picture.
    set -u
    env | sort > "$JOB_DIR/process.env"
    raw_file="$(printf '%s\\n' "$RAW_FILES" | head -n 1)"
    cp "$raw_file" "$OUTPUT_DIR/$FILE_BASE-toy.jpg"
    python3 -m station.result_file --success --message "toy picture" --file "$OUTPUT_DIR/$FILE_BASE-toy.jpg" \\
        --db daylight_pass=1 --db gain="$SETTING_GAIN"
    """


def read_env_dump(path: Path) -> dict[str, str]:
    """Read an `env | sort` dump into a dict (multi-line values keep only their first line)."""
    values = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values
