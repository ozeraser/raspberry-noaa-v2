"""Tests: clash resolution - device overlap, memory budget, priority, higher pass, earlier pass.

Run: cd ~/raspberry-noaa-v2 && python3 -m unittest station.tests.test_clashes -v
"""
from __future__ import annotations

import unittest

from station.clashes import Reservation, rank_key, resolve_clashes
from station.models import Event

# a whole-minute start time, so `at` rounding does not blur the tests
BASE_UNIX = 1_800_000_000 - (1_800_000_000 % 60)


def make_event(plugin_name: str, start_offset: int, duration: int = 600, priority: int = 10,
               max_elevation: int = 40, devices: list[str] | None = None, memory_mb: int = 100,
               process_minutes: int = 0, target_name: str = "SAT") -> Event:
    return Event(plugin_name=plugin_name, target_type="satellite_pass", target_name=target_name,
                 start_unix=BASE_UNIX + start_offset, end_unix=BASE_UNIX + start_offset + duration,
                 max_elevation=max_elevation, priority=priority,
                 devices=["sdr"] if devices is None else devices, memory_mb=memory_mb,
                 process_minutes=process_minutes)


def names(events: list[Event]) -> list[str]:
    return [event.plugin_name for event in events]


class ClashTests(unittest.TestCase):
    def resolve(self, events, reservations=None, budget=1000, gap=0):
        return resolve_clashes(events, reservations or [], budget, gap)

    def test_no_overlap_keeps_everything_in_time_order(self) -> None:
        later = make_event("later", 3600)
        earlier = make_event("earlier", 0)
        kept, dropped = self.resolve([later, earlier])
        self.assertEqual(names(kept), ["earlier", "later"])
        self.assertEqual(dropped, [])

    def test_same_device_overlap_drops_one(self) -> None:
        first = make_event("first", 0)
        second = make_event("second", 300)
        kept, dropped = self.resolve([first, second])
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(dropped), 1)
        self.assertIn("needs the sdr", dropped[0][1])

    def test_different_devices_may_overlap(self) -> None:
        radio = make_event("radio", 0, devices=["sdr"])
        telescope = make_event("telescope", 60, devices=["mount", "camera"])
        kept, dropped = self.resolve([radio, telescope])
        self.assertEqual(len(kept), 2)

    def test_partly_shared_devices_clash(self) -> None:
        camera_only = make_event("camera-only", 0, devices=["camera"])
        telescope = make_event("telescope", 60, devices=["mount", "camera"], priority=20)
        kept, dropped = self.resolve([camera_only, telescope])
        self.assertEqual(names(kept), ["telescope"])
        self.assertIn("camera", dropped[0][1])

    def test_higher_priority_wins(self) -> None:
        low = make_event("low", 0, priority=10, max_elevation=80)
        high = make_event("high", 120, priority=50, max_elevation=20)
        kept, dropped = self.resolve([low, high])
        self.assertEqual(names(kept), ["high"])
        self.assertEqual(names([dropped[0][0]]), ["low"])

    def test_equal_priority_higher_pass_wins(self) -> None:
        low_pass = make_event("low-pass", 0, max_elevation=25)
        high_pass = make_event("high-pass", 120, max_elevation=70)
        kept, _ = self.resolve([low_pass, high_pass])
        self.assertEqual(names(kept), ["high-pass"])

    def test_equal_priority_and_elevation_earlier_wins(self) -> None:
        later = make_event("later", 120)
        earlier = make_event("earlier", 0)
        kept, _ = self.resolve([later, earlier])
        self.assertEqual(names(kept), ["earlier"])

    def test_rank_key_order(self) -> None:
        events = [make_event("c", 0, priority=1), make_event("a", 10, priority=9, max_elevation=10),
                  make_event("b", 5, priority=9, max_elevation=10)]
        self.assertEqual(names(sorted(events, key=rank_key)), ["b", "a", "c"])

    def test_gap_between_jobs_on_same_device(self) -> None:
        first = make_event("first", 0, duration=600)
        # starts 60 s after the first ends: fine without a gap, a clash with a 120 s gap
        second = make_event("second", 660)
        kept, _ = self.resolve([first, second], gap=0)
        self.assertEqual(len(kept), 2)
        kept, dropped = self.resolve([first, second], gap=120)
        self.assertEqual(len(kept), 1)

    def test_memory_budget_stops_two_heavy_jobs(self) -> None:
        radio = make_event("radio", 0, devices=["sdr"], memory_mb=200, priority=50)
        telescope = make_event("telescope", 60, devices=["camera"], memory_mb=200)
        kept, dropped = self.resolve([radio, telescope], budget=300)
        self.assertEqual(names(kept), ["radio"])
        self.assertIn("300 MB budget", dropped[0][1])

    def test_memory_window_includes_processing_time(self) -> None:
        # the first job's pass ends at +600 but it processes for 10 minutes afterwards
        decoding = make_event("decoding", 0, devices=["sdr"], memory_mb=200, process_minutes=10, priority=50)
        camera = make_event("camera", 900, devices=["camera"], memory_mb=200)
        kept, _ = self.resolve([decoding, camera], budget=300)
        self.assertEqual(names(kept), ["decoding"])
        camera_later = make_event("camera", 1300, devices=["camera"], memory_mb=200)
        kept, _ = self.resolve([decoding, camera_later], budget=300)
        self.assertEqual(len(kept), 2)

    def test_light_jobs_share_memory(self) -> None:
        radio = make_event("radio", 0, devices=["sdr"], memory_mb=100)
        camera = make_event("camera", 60, devices=["camera"], memory_mb=100)
        kept, _ = self.resolve([radio, camera], budget=300)
        self.assertEqual(len(kept), 2)

    def test_reservation_from_someone_else_blocks_the_sdr(self) -> None:
        candidate = make_event("mine", 0)
        reservation = Reservation("ISS (ZARYA)", BASE_UNIX + 300, BASE_UNIX + 900)
        kept, dropped = self.resolve([candidate], [reservation])
        self.assertEqual(kept, [])
        self.assertIn("scheduled by something else", dropped[0][1])

    def test_reservation_does_not_block_other_devices(self) -> None:
        candidate = make_event("telescope", 0, devices=["mount"])
        reservation = Reservation("METEOR-M2 3", BASE_UNIX, BASE_UNIX + 900)
        kept, _ = self.resolve([candidate], [reservation])
        self.assertEqual(len(kept), 1)


if __name__ == "__main__":
    unittest.main()
