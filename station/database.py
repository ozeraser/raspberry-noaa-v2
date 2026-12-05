"""The web panel's database (db/panel.db): pass rows for the Passes page, results for Captures.

What it does:
    predict_passes   one row per scheduled pass; the Passes page lists them and the admin page
                     removes a pass with `atrm <at_job_id>`.
    decoded_passes   one row per finished capture; file_path is the file base name the pictures
                     in /srv/images start with. The Captures page joins the two tables on
                     pass_start, so a capture only shows when its pass row exists.

    Rows are written the same way scripts/receive_meteor.sh and the ISS recorder write them. The
    core only ever deletes predict_passes rows that match its own job records exactly
    (pass_start, sat_name and at_job_id) and never uses INSERT OR REPLACE on predict_passes,
    because pass_start is that table's primary key and a replace would silently overwrite a row
    that belongs to someone else.

Inputs:
    The database path (DB_FILE in ~/.noaa-v2.conf).

Example:
    database = PassDatabase(Path("/home/pi/raspberry-noaa-v2/db/panel.db"))
    database.insert_predicted_pass(event, at_job_id=17)
    database.file_decoded_pass(event.start_unix, "METEOR-M2-3-20261203-114302", {"daylight_pass": 1})
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from station.models import Event

# decoded_passes columns a plugin may set through its result file (see docs/plugins.md)
DECODED_PASS_COLUMNS = (
    "daylight_pass", "is_noaa", "sat_type", "img_count", "has_spectrogram", "has_pristine",
    "has_polar_az_el", "has_polar_direction", "has_histogram", "gain",
)


class PassDatabase:
    """Small wrapper with one method per thing the core does to the database."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def connect(self) -> sqlite3.Connection:
        # the web panel and other jobs use the same file; wait for their locks instead of failing
        connection = sqlite3.connect(str(self.db_path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Open, commit (or roll back on error) and always close the connection."""
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def rows_ending_after(self, unix_time: int) -> list[dict[str, Any]]:
        """predict_passes rows that are still to come or under way."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "SELECT sat_name, pass_start, pass_end, at_job_id FROM predict_passes WHERE pass_end > ?",
                (unix_time,))
            return [dict(row) for row in cursor.fetchall()]

    def insert_predicted_pass(self, event: Event, at_job_id: int) -> bool:
        """Add the pass to the Passes page. False when a row with that start time already exists."""
        sql = ("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active, "
               "pass_start_azimuth, azimuth_at_max, direction, at_job_id) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)")
        values = (event.target_name, event.start_unix, event.end_unix, event.max_elevation,
                  event.start_azimuth, event.azimuth_at_max, event.direction, at_job_id)
        try:
            with self.transaction() as connection:
                connection.execute(sql, values)
            return True
        except sqlite3.IntegrityError:
            return False

    def delete_predicted_pass(self, pass_start: int, sat_name: str, at_job_id: int) -> int:
        """Delete our own row only: all three values must match. Returns the number deleted."""
        with self.transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM predict_passes WHERE pass_start = ? AND sat_name = ? AND at_job_id = ?",
                (pass_start, sat_name, at_job_id))
            return cursor.rowcount

    def existing_columns(self, connection: sqlite3.Connection, table: str) -> set[str]:
        """Column names of a table (older databases may lack the newer columns)."""
        return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}

    def file_decoded_pass(self, pass_start: int, file_path: str, columns: dict[str, Any]) -> int:
        """Record a finished capture and mark its pass as done. Returns the decoded_passes id.

        Running the same job again (to re-process a recording) updates its row instead of
        adding a second one.
        """
        with self.transaction() as connection:
            available = self.existing_columns(connection, "decoded_passes")
            values = {name: value for name, value in columns.items()
                      if name in DECODED_PASS_COLUMNS and name in available}
            row_id = self.find_decoded_pass(connection, pass_start, file_path)
            if row_id is None:
                row_id = self.insert_decoded_pass(connection, pass_start, file_path, values)
            elif values:
                assignments = ", ".join(f"{name} = ?" for name in values)
                connection.execute(f"UPDATE decoded_passes SET {assignments} WHERE id = ?",
                                   (*values.values(), row_id))
            # same as receive_meteor.sh: the pass is no longer "active" on the Passes page
            connection.execute("UPDATE predict_passes SET is_active = 0 WHERE pass_start = ?", (pass_start,))
            return row_id

    def find_decoded_pass(self, connection: sqlite3.Connection, pass_start: int, file_path: str) -> int | None:
        row = connection.execute("SELECT id FROM decoded_passes WHERE pass_start = ? AND file_path = ?",
                                 (pass_start, file_path)).fetchone()
        return None if row is None else int(row["id"])

    def insert_decoded_pass(self, connection: sqlite3.Connection, pass_start: int, file_path: str,
                            values: dict[str, Any]) -> int:
        names = ["pass_start", "file_path", *values.keys()]
        placeholders = ", ".join("?" for _ in names)
        cursor = connection.execute(
            f"INSERT INTO decoded_passes ({', '.join(names)}) VALUES ({placeholders})",
            (pass_start, file_path, *values.values()))
        return int(cursor.lastrowid)
