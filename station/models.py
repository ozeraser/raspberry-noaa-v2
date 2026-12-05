"""The Event: one planned observation for one plugin (a satellite pass, later a telescope slot).

What it does:
    Holds the facts about a planned observation (when, how high, which way it travels) and
    derives the names the rest of the core uses: the job id, the file base name, the travel
    direction and the side of the sky.

Inputs:
    Built by a plan source (station/plan_sources.py) from predict output or an external plan.

Example:
    event = Event(plugin_name="meteor-lrpt", target_type="satellite_pass",
                  target_name="METEOR-M2 3", start_unix=1764762182, end_unix=1764763094,
                  max_elevation=54, start_azimuth=12, azimuth_at_max=95)
    event.job_id      # 'meteor-lrpt-20251203-114302'
    event.file_base   # 'METEOR-M2-3-20251203-114302' (the name the classic scripts use)
    event.direction   # 'Southbound'
"""
from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Event:
    """One planned observation."""

    plugin_name: str
    target_type: str
    target_name: str
    start_unix: int
    end_unix: int
    max_elevation: int = 0
    start_azimuth: int | None = None
    azimuth_at_max: int | None = None
    norad_id: int | None = None
    tle_file: str = ""
    priority: int = 0
    devices: list[str] = field(default_factory=list)
    memory_mb: int = 0
    process_minutes: int = 0
    source: str = "local"

    @property
    def utc_stamp(self) -> str:
        """Start time as YYYYmmdd-HHMMSS in UTC, the stamp the classic file names use."""
        return time.strftime("%Y%m%d-%H%M%S", time.gmtime(self.start_unix))

    @property
    def job_id(self) -> str:
        return f"{self.plugin_name}-{self.utc_stamp}"

    @property
    def file_base(self) -> str:
        """e.g. 'METEOR-M2-3-20261203-114302': spaces become '-', odd characters are dropped."""
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "", self.target_name.replace(" ", "-"))
        return f"{safe_name}-{self.utc_stamp}"

    @property
    def duration_seconds(self) -> int:
        return self.end_unix - self.start_unix

    @property
    def at_start_unix(self) -> int:
        """`at` only knows whole minutes, so a job really starts at the start of its minute."""
        return self.start_unix - (self.start_unix % 60)

    @property
    def busy_until_unix(self) -> int:
        """When the job is expected to be finished, processing included (for the memory check)."""
        return self.end_unix + self.process_minutes * 60

    @property
    def direction(self) -> str | None:
        """Southbound when the pass starts in the north (azimuth up to 90 or from 270), as before."""
        if self.start_azimuth is None:
            return None
        if self.start_azimuth <= 90 or self.start_azimuth >= 270:
            return "Southbound"
        return "Northbound"

    @property
    def pass_side(self) -> str:
        """E when the satellite is highest in the eastern half of the sky, otherwise W."""
        if self.azimuth_at_max is not None and 0 <= self.azimuth_at_max <= 180:
            return "E"
        return "W"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Event":
        known = {name for name in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in data.items() if key in known})


def describe_time(unix_time: int) -> str:
    """Local time for log lines, e.g. '05-12 11:43:02'."""
    return time.strftime("%d-%m %H:%M:%S", time.localtime(unix_time))
