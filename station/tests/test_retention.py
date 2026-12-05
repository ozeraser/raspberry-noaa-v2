"""Tests: retention limits (scripts/tools/prune_recordings.sh and the METEOR wrapper).

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_retention -v
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from station.retention import prune_raw_data
from station.tests.helpers import REPO_DIR

SCRIPTS_DIR = REPO_DIR / "scripts"
DAY_SECONDS = 86400


class RetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="retention-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def make_file(self, name: str, size_kb: int, age_days: float) -> Path:
        path = self.folder / name
        path.write_bytes(b"x" * size_kb * 1024)
        moment = time.time() - age_days * DAY_SECONDS
        os.utime(path, (moment, moment))
        return path

    def remaining(self) -> list[str]:
        return sorted(path.name for path in self.folder.iterdir())

    def test_age_limit(self) -> None:
        self.make_file("old.cadu", 10, 20)
        self.make_file("new.cadu", 10, 1)
        message = prune_raw_data(SCRIPTS_DIR, self.folder, 14, 0, ["*.cadu"])
        self.assertEqual(self.remaining(), ["new.cadu"])
        self.assertIn("Removed 1 old recording file(s)", message)

    def test_size_limit_removes_oldest_first(self) -> None:
        self.make_file("a-oldest.cadu", 600, 3)
        self.make_file("b-middle.cadu", 600, 2)
        self.make_file("c-newest.cadu", 600, 1)
        prune_raw_data(SCRIPTS_DIR, self.folder, 0, 1, ["*.cadu"])   # 1 MB allowed, 1.8 MB present
        self.assertEqual(self.remaining(), ["c-newest.cadu"])

    def test_only_matching_patterns_are_touched(self) -> None:
        self.make_file("old.wav", 10, 30)
        self.make_file("old.png", 10, 30)
        self.make_file("notes.md", 10, 30)
        prune_raw_data(SCRIPTS_DIR, self.folder, 14, 0, ["*.wav", "*.png"])
        self.assertEqual(self.remaining(), ["notes.md"])

    def test_zero_limits_do_nothing(self) -> None:
        self.make_file("old.cadu", 10, 300)
        self.assertEqual(prune_raw_data(SCRIPTS_DIR, self.folder, 0, 0, ["*.cadu"]), "")
        self.assertEqual(self.remaining(), ["old.cadu"])

    def test_file_names_with_spaces(self) -> None:
        self.make_file("old pass.cadu", 10, 30)
        prune_raw_data(SCRIPTS_DIR, self.folder, 14, 0, ["*.cadu"])
        self.assertEqual(self.remaining(), [])

    def test_meteor_wrapper_keeps_its_old_behaviour(self) -> None:
        self.make_file("old.cadu", 10, 30)
        self.make_file("old.gcp", 10, 30)
        self.make_file("old.txt", 10, 30)
        script = SCRIPTS_DIR / "tools" / "prune_meteor_recordings.sh"
        completed = subprocess.run([str(script), str(self.folder), "14", "0"], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(self.remaining(), ["old.txt"])
        self.assertIn("Removed 2", completed.stdout)

    def test_missing_folder_is_fine(self) -> None:
        self.assertEqual(prune_raw_data(SCRIPTS_DIR, self.folder / "nope", 14, 10, ["*.cadu"]), "")


if __name__ == "__main__":
    unittest.main()
