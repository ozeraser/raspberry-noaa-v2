"""Plain-words logging to the station's normal log file.

What it does:
    Writes lines in the same format as scripts/common.sh's log() function, so the plugin core's
    messages sit next to the rest of the station's messages in /var/log/raspberry-noaa-v2/output.log:
        05-12-2026 11:43 station INFO : Scheduled meteor-lrpt for METEOR-M2 3 at 11:43 (at job 17)
    Each line is also printed, so a person running the CLI by hand sees it straight away.

Inputs:
    The log file path and the log level (DEBUG, INFO, WARN or ERROR) from the station settings.

Example:
    log = StationLog(Path("/var/log/raspberry-noaa-v2/output.log"), "INFO")
    log.info("Starting the plugin scheduler")
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

LEVELS = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}


class StationLog:
    """Append-only logger that never stops the station when the log file cannot be written."""

    def __init__(self, log_file: Path | None, level: str = "INFO",
                 source_name: str = "station", echo: bool = True) -> None:
        self.log_file = log_file
        self.level = level if level in LEVELS else "INFO"
        self.source_name = source_name
        self.echo = echo
        self.warned_about_file = False

    def debug(self, message: str) -> None:
        self.write("DEBUG", message)

    def info(self, message: str) -> None:
        self.write("INFO", message)

    def warn(self, message: str) -> None:
        self.write("WARN", message)

    def error(self, message: str) -> None:
        self.write("ERROR", message)

    def write(self, level: str, message: str) -> None:
        """Write one line if the level is at or above the configured level."""
        if LEVELS[level] < LEVELS[self.level]:
            return
        if self.echo:
            print(f"{level} : {message}", flush=True)
        if self.log_file is None:
            return
        timestamp = time.strftime("%d-%m-%Y %H:%M")
        line = f"{timestamp} {self.source_name} {level} : {message}\n"
        try:
            with open(self.log_file, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as error:
            # Losing a log line is better than failing a satellite pass because /var/log is
            # read-only or missing; say so once on stderr.
            if not self.warned_about_file:
                print(f"WARN : cannot write to {self.log_file}: {error}", file=sys.stderr)
                self.warned_about_file = True
