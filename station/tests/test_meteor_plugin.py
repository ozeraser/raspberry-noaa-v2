"""Tests: the meteor-lrpt plugin - settings that follow the classic config, a dry-run schedule
with fake predict output, and a full run with fake SatDump / MeteorDemod / image scripts that
checks the environment, the file names and the database rows the web panel reads.

When ~/plugin-inputs/METEOR-M2-3-20261203-114302.cadu exists (a real recording) the fake SatDump
"records" it, so the file saved to the SD-card folder is checked byte for byte.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_meteor_plugin -v
"""
from __future__ import annotations

import json
import subprocess
import time
import unittest
from pathlib import Path

from station.plugin import load_plugin
from station.tests.helpers import REPO_DIR, TestStation, write_predict_spec

NOW = int(time.time())
REAL_CADU = Path.home() / "plugin-inputs" / "METEOR-M2-3-20261203-114302.cadu"
CLASSIC_SETTINGS = {
    "METEOR_M2_3_SCHEDULE": "true", "METEOR_M2_4_SCHEDULE": "true", "METEOR_M2_3_GAIN": "29.7",
    "METEOR_M2_3_SAT_MIN_ELEV": "30", "METEOR_M2_3_SCHEDULE_SUN_MIN_ELEV": "-6",
    "METEOR_M2_3_SUN_MIN_ELEV": "6", "METEOR_M2_3_ENABLE_BIAS_TEE": "", "METEOR_M2_3_FREQ_OFFSET": "0",
    "METEOR_M2_3_SDR_DEVICE_ID": "0", "USE_DEVICE_STRING": "false", "RECEIVER_TYPE": "rtlsdr",
    "METEOR_DECODER": "meteordemod", "FLIP_METEOR_IMG": "true", "METEOR_IMAGE_QUALITY": "90",
    "PRODUCE_POLAR_AZ_EL": "false", "PRODUCE_POLAR_DIRECTION": "true", "DELETE_METEOR_AUDIO": "false",
    "METEOR_RECORDINGS_KEEP_DAYS": "14", "METEOR_RECORDINGS_MAX_MB": "500",
    "CONTRIBUTE_TO_COMMUNITY_COMPOSITES": "false",
}


def meteor_pass(start_offset: int, max_elevation: int, start_azimuth: int = 10) -> dict:
    return {"start": NOW + start_offset, "duration": 900, "max_elevation": max_elevation,
            "start_azimuth": start_azimuth, "azimuth_at_max": 95}


class MeteorPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation(link_repo_plugins=True, extra_conf=CLASSIC_SETTINGS)
        self.station.write_plugins_yml("plugins:\n  iss:\n    enabled: false\n")

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_cli(self, *arguments: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        environment = self.station.environment(extra_env)
        completed = subprocess.run(["python3", "-m", "station", *arguments], capture_output=True, text=True,
                                   env=environment, cwd=str(self.station.home), timeout=300)
        return completed

    def test_plugin_folder_is_valid(self) -> None:
        plugin = load_plugin(REPO_DIR / "plugins" / "meteor-lrpt")
        self.assertEqual(plugin.devices, ["sdr"])
        self.assertEqual([target.satellites for target in plugin.targets], [["METEOR-M2 3"], ["METEOR-M2 4"]])
        for step in ("acquire", "process"):
            self.assertIsNotNone(plugin.step_path(step))

    def test_settings_follow_the_classic_config(self) -> None:
        self.station.write_conf({**CLASSIC_SETTINGS, "METEOR_M2_3_GAIN": "33.8", "METEOR_M2_3_ENABLE_BIAS_TEE": "-T",
                                 "METEOR_M2_3_SAT_MIN_ELEV": "25"})
        listing = json.loads(self.run_cli("list-plugins", "--json").stdout)
        meteor = next(entry for entry in listing if entry["name"] == "meteor-lrpt")
        values = {setting["name"]: setting["value"] for setting in meteor["settings"]}
        self.assertEqual(values["gain"], 33.8)
        self.assertEqual(values["bias_tee"], True)
        self.assertEqual(values["min_elevation"], 25)
        self.assertEqual(values["raw_max_mb"], 500)

    def test_dry_run_schedule(self) -> None:
        spec = write_predict_spec(self.station, {
            "METEOR-M2 3": [meteor_pass(3600, 54), meteor_pass(9000, 20)],
            # overlaps the first M2 3 pass but is lower, so it loses
            "METEOR-M2 4": [meteor_pass(3900, 40), meteor_pass(20000, 66, start_azimuth=200)],
        })
        completed = self.run_cli("schedule", "--dry-run", extra_env={"FAKE_PREDICT_SPEC": str(spec)})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        output = completed.stdout
        self.assertEqual(output.count("Would schedule meteor-lrpt"), 2, output)
        self.assertIn("Would schedule meteor-lrpt METEOR-M2 3", output)
        self.assertIn("Would schedule meteor-lrpt METEOR-M2 4", output)
        self.assertIn("Not scheduling meteor-lrpt METEOR-M2 4", output)
        self.assertIn("needs the sdr during meteor-lrpt METEOR-M2 3", output)
        self.assertEqual(self.station.at_jobs(), {})

    def test_switching_a_satellite_off(self) -> None:
        self.station.write_conf({**CLASSIC_SETTINGS, "METEOR_M2_4_SCHEDULE": "false"})
        spec = write_predict_spec(self.station, {"METEOR-M2 3": [meteor_pass(3600, 54)],
                                                 "METEOR-M2 4": [meteor_pass(20000, 66)]})
        output = self.run_cli("schedule", "--dry-run", extra_env={"FAKE_PREDICT_SPEC": str(spec)}).stdout
        self.assertEqual(output.count("Would schedule"), 1)
        self.assertIn("switched off by setting 'schedule_m2_4'", output)

    def test_full_run_with_fake_tools(self) -> None:
        spec = write_predict_spec(self.station, {"METEOR-M2 3": [meteor_pass(3600, 54, start_azimuth=200)]})
        extra = {"FAKE_PREDICT_SPEC": str(spec)}
        if REAL_CADU.exists():
            extra["FAKE_CADU_FILE"] = str(REAL_CADU)
        scheduled = self.run_cli("schedule", extra_env=extra)
        self.assertEqual(scheduled.returncode, 0, scheduled.stdout + scheduled.stderr)
        job = next(iter(self.station.at_jobs().values()))
        job_id = job["command"].split()[-1]

        completed = self.run_cli("run", job_id, extra_env=extra)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        file_base = "METEOR-M2-3-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime(NOW + 3600))
        self.check_satdump_call()
        self.check_meteordemod_call(file_base)
        self.check_saved_recording(file_base)
        self.check_pictures(file_base)
        self.check_database_rows(file_base)
        self.check_annotation_values()

    def check_satdump_call(self) -> None:
        call = self.station.tool_calls("satdump")[0]
        arguments = call["args"]
        self.assertEqual(arguments[:2], ["live", "meteor_m2-x_lrpt"])
        for option, value in (("--source", "rtlsdr"), ("--samplerate", "1.024e6"), ("--frequency", "137.9000e6"),
                              ("--gain", "29.7"), ("--ppm_correction", "0")):
            self.assertEqual(arguments[arguments.index(option) + 1], value)
        self.assertNotIn("--bias", arguments)
        self.assertGreater(int(arguments[arguments.index("--timeout") + 1]), 3000)
        self.assertEqual(call["env"]["TARGET_NAME"], "METEOR-M2 3")

    def check_meteordemod_call(self, file_base: str) -> None:
        arguments = self.station.tool_calls("meteordemod")[0]["args"]
        self.assertEqual(arguments[arguments.index("-sat") + 1], "METEOR-M-2-3")
        self.assertEqual(arguments[arguments.index("-s") + 1], "72000")
        self.assertTrue(arguments[arguments.index("-i") + 1].endswith(f"/{file_base}.cadu"))
        self.assertEqual(arguments[arguments.index("-t") + 1], str(self.station.home / "tmp" / "meteor-lrpt.tle"))

    def check_saved_recording(self, file_base: str) -> None:
        saved = self.station.audio / "meteor" / f"{file_base}.cadu"
        self.assertTrue(saved.exists(), "the .cadu must be kept in METEOR_AUDIO_OUTPUT")
        if REAL_CADU.exists():
            self.assertEqual(saved.read_bytes(), REAL_CADU.read_bytes())
        self.assertEqual(list((self.station.ramfs / "station").glob("*")), [], "RAM work folder cleaned up")
        self.assertEqual(list((self.station.home / "tmp" / "meteor").glob("*")), [])

    def check_pictures(self, file_base: str) -> None:
        for name in ("equidistant_321", "spread_321", "mercator_221"):
            self.assertTrue((self.station.images / f"{file_base}-{name}.jpg").exists(), name)
            self.assertTrue((self.station.images / "thumb" / f"{file_base}-{name}.jpg").exists(), name)
        website_thumbnail = self.station.images / "thumb" / f"{file_base}-website-thumbnail.jpg"
        self.assertEqual(website_thumbnail.read_bytes(), b"fake jpg equidistant_321")
        self.assertTrue((self.station.images / f"{file_base}-polar-direction.png").exists())
        self.assertFalse((self.station.images / f"{file_base}-polar-azel.jpg").exists())

    def check_database_rows(self, file_base: str) -> None:
        rows = self.station.query("SELECT * FROM decoded_passes")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["file_path"], file_base)
        self.assertEqual(row["pass_start"], NOW + 3600)
        self.assertEqual((row["daylight_pass"], row["sat_type"], row["has_spectrogram"]), (1, 0, 0))
        self.assertEqual((row["has_polar_az_el"], row["has_polar_direction"], row["gain"]), (0, 1, 29.7))
        passes = self.station.query("SELECT sat_name, is_active, direction FROM predict_passes")
        self.assertEqual(passes, [{"sat_name": "METEOR-M2 3", "is_active": 0, "direction": "Northbound"}])

    def check_annotation_values(self) -> None:
        annotation = self.station.tool_calls("annotate")[0]
        self.assertEqual(annotation["sat_name"], "METEOR-M2 3")
        self.assertEqual(annotation["sat_max_elevation"], "54")
        self.assertEqual(annotation["pass_direction"], "Northbound")
        self.assertEqual(annotation["gain"], "29.7")
        self.assertEqual(annotation["sun_elev"], "20")

    def test_failed_recording_is_reported(self) -> None:
        spec = write_predict_spec(self.station, {"METEOR-M2 3": [meteor_pass(3600, 54)]})
        empty = self.station.root / "empty.cadu"
        empty.write_bytes(b"")
        extra = {"FAKE_PREDICT_SPEC": str(spec), "FAKE_CADU_FILE": str(empty)}
        self.run_cli("schedule", extra_env=extra)
        job_id = next(iter(self.station.at_jobs().values()))["command"].split()[-1]
        completed = self.run_cli("run", job_id, extra_env=extra)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("SatDump wrote no recording", completed.stdout)
        self.assertEqual(self.station.query("SELECT * FROM decoded_passes"), [])


if __name__ == "__main__":
    unittest.main()
