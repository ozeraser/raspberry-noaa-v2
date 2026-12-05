"""Tests: the iss plugin - dry-run scheduling against METEOR passes, and full runs.

The full run uses fake SatDump/sox/convert and, by default, a stand-in demodulator. When numpy,
scipy and Pillow are installed, a second test builds a synthetic recording with
plugins/iss/tools/make_test_iq.py and runs the real iss_iq_demod.py on it (skipped otherwise).

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_iss_plugin -v
"""
from __future__ import annotations

import importlib.util
import math
import struct
import subprocess
import time
import unittest
import wave
from pathlib import Path

from station.plugin import load_plugin
from station.tests.helpers import FAKE_STATION_DIR, REPO_DIR, TestStation, write_predict_spec

NOW = int(time.time())
HAVE_DSP_MODULES = all(importlib.util.find_spec(name) is not None for name in ("numpy", "scipy", "PIL"))


def iss_pass(start_offset: int, max_elevation: int) -> dict:
    return {"start": NOW + start_offset, "duration": 600, "max_elevation": max_elevation,
            "start_azimuth": 220, "azimuth_at_max": 300}


def expected_label(start_offset: int, max_elevation: int) -> str:
    return f"ISS-{time.strftime('%Y%m%d-%H%M%S', time.localtime(NOW + start_offset))}-elev{max_elevation}"


class IssPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.station = TestStation(link_repo_plugins=True)
        self.station.write_plugins_yml("plugins:\n  iss:\n    enabled: true\n  meteor-lrpt:\n    enabled: true\n")

    def tearDown(self) -> None:
        self.station.cleanup()

    def run_cli(self, *arguments: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", "-m", "station", *arguments], capture_output=True, text=True,
                              env=self.station.environment(extra_env), cwd=str(self.station.home), timeout=600)

    def test_plugin_folder_is_valid(self) -> None:
        plugin = load_plugin(REPO_DIR / "plugins" / "iss")
        self.assertEqual(plugin.targets[0].satellites, ["ISS (ZARYA)"])
        self.assertEqual(plugin.targets[0].tle_source, "amateur")
        self.assertEqual(plugin.process_nice, 19)
        self.assertFalse(plugin.enabled_by_default)

    def test_no_station_specific_values_in_the_plugin(self) -> None:
        for path in (REPO_DIR / "plugins" / "iss").rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                text = path.read_text(errors="replace")
                self.assertNotIn("/home/pi", text, path)
                self.assertNotIn("iss-recorder", text, path)

    def test_weather_pass_wins_over_iss(self) -> None:
        spec = write_predict_spec(self.station, {
            "ISS (ZARYA)": [iss_pass(3600, 45), iss_pass(9000, 35), iss_pass(15000, 12)],
            "METEOR-M2 3": [{"start": NOW + 3500, "duration": 900, "max_elevation": 31,
                             "start_azimuth": 10, "azimuth_at_max": 95}],
        })
        completed = self.run_cli("schedule", "--dry-run", extra_env={"FAKE_PREDICT_SPEC": str(spec)})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        output = completed.stdout
        self.assertIn("Would schedule meteor-lrpt METEOR-M2 3", output)
        self.assertEqual(output.count("Would schedule iss ISS (ZARYA)"), 1, output)
        self.assertIn("Not scheduling iss ISS (ZARYA)", output)
        self.assertIn("needs the sdr during meteor-lrpt METEOR-M2 3", output)
        predict_calls = self.station.tool_calls("predict")
        self.assertIn(["-t", "iss.tle", "-p", "ISS (ZARYA)"], [call["args"][:4] for call in predict_calls])

    def schedule_and_run(self, extra: dict) -> tuple[subprocess.CompletedProcess, str]:
        spec = write_predict_spec(self.station, {"ISS (ZARYA)": [iss_pass(3600, 41)]})
        extra = {"FAKE_PREDICT_SPEC": str(spec), **extra}
        scheduled = self.run_cli("schedule", extra_env=extra)
        self.assertEqual(scheduled.returncode, 0, scheduled.stdout + scheduled.stderr)
        job_id = next(iter(self.station.at_jobs().values()))["command"].split()[-1]
        return self.run_cli("run", job_id, extra_env=extra), expected_label(3600, 41)

    def test_full_run_with_stand_in_demodulator(self) -> None:
        completed, label = self.schedule_and_run({"ISS_DEMOD_SCRIPT": str(FAKE_STATION_DIR / "fake_iss_demod.py")})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        satdump_arguments = self.station.tool_calls("satdump")[0]["args"]
        self.assertEqual(satdump_arguments[0], "record")
        for option, value in (("--source", "rtlsdr"), ("--samplerate", "250e3"), ("--frequency", "145812500"),
                              ("--gain", "45.0"), ("--baseband_format", "cs8")):
            self.assertEqual(satdump_arguments[satdump_arguments.index(option) + 1], value)
        demod_call = self.station.tool_calls("iss_demod")[0]
        self.assertEqual(demod_call["title"], label)
        self.assertGreater(demod_call["raw_size"], 0)
        self.check_outputs(label)
        self.assertIn("2 packets decoded", completed.stdout)

    def check_outputs(self, label: str) -> None:
        iss_folder = self.station.audio / "iss"
        for part in ("145800.wav", "145825.wav", "145800.png", "145825.png", "waterfall.png", "packets.txt"):
            self.assertTrue((iss_folder / f"{label}-{part}").exists(), part)
        self.assertEqual(list(iss_folder.glob("*.cs8")), [], "the raw recording is not kept")
        for part in ("waterfall.png", "145800.png", "145825.png", "packets.txt"):
            self.assertTrue((self.station.images / f"{label}-{part}").exists(), part)
        for part in ("waterfall.png", "145800.png", "145825.png", "website-thumbnail.jpg"):
            self.assertTrue((self.station.images / "thumb" / f"{label}-{part}").exists(), part)
        rows = self.station.query("SELECT * FROM decoded_passes")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["file_path"], label)
        self.assertEqual(row["pass_start"], NOW + 3600)
        self.assertEqual((row["daylight_pass"], row["is_noaa"], row["sat_type"], row["img_count"],
                          row["has_spectrogram"], row["gain"]), (1, 0, 0, 3, 0, 45.0))
        self.assertEqual(self.station.query("SELECT sat_name, is_active FROM predict_passes"),
                         [{"sat_name": "ISS (ZARYA)", "is_active": 0}])

    @unittest.skipUnless(HAVE_DSP_MODULES, "numpy, scipy and Pillow are not installed here")
    def test_full_run_with_real_demodulator_on_synthetic_recording(self) -> None:
        tones_path = self.station.root / "tones.wav"
        write_tone_wav(tones_path, seconds=20)
        iq_path = self.station.root / "synthetic.cs8"
        subprocess.run(["python3", str(REPO_DIR / "plugins" / "iss" / "tools" / "make_test_iq.py"),
                        str(tones_path), str(iq_path)], check=True, capture_output=True, timeout=600)
        completed, label = self.schedule_and_run({"FAKE_IQ_FILE": str(iq_path)})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.check_outputs(label)


def write_tone_wav(path: Path, seconds: int) -> None:
    """1200/2200 Hz tones like packet radio, 16-bit mono at 44.1 kHz (standard library only)."""
    rate = 44100
    frames = bytearray()
    for index in range(rate * seconds):
        frequency = 1200 if (index // 367) % 2 == 0 else 2200
        frames += struct.pack("<h", int(12000 * math.sin(2 * math.pi * frequency * index / rate)))
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(bytes(frames))


if __name__ == "__main__":
    unittest.main()
