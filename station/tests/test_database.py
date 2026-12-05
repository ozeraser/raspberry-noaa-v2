"""Tests: filing results into decoded_passes in a database built from the repo's real migrations.

Also checks the rows show up through the same joins the web panel uses
(webpanel/App/Models/Capture.php getList and Pass.php getList).

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_database -v
"""
from __future__ import annotations

import unittest

from station.database import PassDatabase
from station.models import Event
from station.tests.helpers import TestStation

PASS_START = 1_800_000_000

# the query of Capture.php getList(), unchanged apart from the paging values
CAPTURES_PAGE_QUERY = """
    SELECT decoded_passes.id, predict_passes.pass_start, file_path, daylight_pass, sat_type, gain,
           predict_passes.sat_name, predict_passes.max_elev, predict_passes.pass_start_azimuth,
           predict_passes.direction, predict_passes.azimuth_at_max
    FROM decoded_passes
    INNER JOIN predict_passes ON predict_passes.pass_start = decoded_passes.pass_start
    ORDER BY decoded_passes.pass_start DESC LIMIT 10 OFFSET 0;
"""


class DatabaseFilingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation()
        self.database = PassDatabase(self.station.db_path)
        self.event = Event(plugin_name="meteor-lrpt", target_type="satellite_pass", target_name="METEOR-M2 3",
                           start_unix=PASS_START, end_unix=PASS_START + 900, max_elevation=54,
                           start_azimuth=12, azimuth_at_max=95)

    def tearDown(self) -> None:
        self.station.cleanup()

    def test_predicted_pass_row_matches_classic_columns(self) -> None:
        self.assertTrue(self.database.insert_predicted_pass(self.event, 17))
        row = self.station.query("SELECT * FROM predict_passes")[0]
        self.assertEqual(row["sat_name"], "METEOR-M2 3")
        self.assertEqual((row["pass_start"], row["pass_end"], row["max_elev"]), (PASS_START, PASS_START + 900, 54))
        self.assertEqual((row["pass_start_azimuth"], row["azimuth_at_max"]), (12, 95))
        self.assertEqual((row["direction"], row["is_active"], row["at_job_id"]), ("Southbound", 1, 17))

    def test_filing_a_capture(self) -> None:
        self.database.insert_predicted_pass(self.event, 17)
        columns = {"daylight_pass": 1, "sat_type": 0, "has_polar_direction": 1, "gain": 29.7,
                   "not_a_column": 5}
        row_id = self.database.file_decoded_pass(PASS_START, "METEOR-M2-3-20270115-080000", columns)
        row = self.station.query("SELECT * FROM decoded_passes WHERE id = ?", (row_id,))[0]
        self.assertEqual(row["file_path"], "METEOR-M2-3-20270115-080000")
        self.assertEqual((row["daylight_pass"], row["sat_type"], row["has_polar_direction"], row["gain"]),
                         (1, 0, 1, 29.7))
        self.assertEqual(row["has_spectrogram"], 0)   # column default
        pass_row = self.station.query("SELECT is_active FROM predict_passes")[0]
        self.assertEqual(pass_row["is_active"], 0)

    def test_filing_again_updates_instead_of_duplicating(self) -> None:
        first_id = self.database.file_decoded_pass(PASS_START, "BASE", {"img_count": 1})
        second_id = self.database.file_decoded_pass(PASS_START, "BASE", {"img_count": 3})
        self.assertEqual(first_id, second_id)
        rows = self.station.query("SELECT img_count FROM decoded_passes")
        self.assertEqual(rows, [{"img_count": 3}])

    def test_capture_appears_on_web_panel_query(self) -> None:
        self.database.insert_predicted_pass(self.event, 17)
        self.database.file_decoded_pass(PASS_START, "METEOR-M2-3-20270115-080000", {"daylight_pass": 1})
        rows = self.station.query(CAPTURES_PAGE_QUERY)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sat_name"], "METEOR-M2 3")
        self.assertEqual(rows[0]["file_path"], "METEOR-M2-3-20270115-080000")

    def test_delete_needs_all_three_values(self) -> None:
        self.database.insert_predicted_pass(self.event, 17)
        self.assertEqual(self.database.delete_predicted_pass(PASS_START, "METEOR-M2 3", 18), 0)
        self.assertEqual(self.database.delete_predicted_pass(PASS_START, "METEOR-M2 4", 17), 0)
        self.assertEqual(self.database.delete_predicted_pass(PASS_START, "METEOR-M2 3", 17), 1)

    def test_insert_refuses_existing_start_time(self) -> None:
        self.station.execute("INSERT INTO predict_passes (sat_name, pass_start, pass_end, max_elev, is_active) "
                             "VALUES ('OTHER', ?, ?, 10, 1)", (PASS_START, PASS_START + 10))
        self.assertFalse(self.database.insert_predicted_pass(self.event, 17))
        self.assertEqual(self.station.query("SELECT sat_name FROM predict_passes"), [{"sat_name": "OTHER"}])


if __name__ == "__main__":
    unittest.main()
