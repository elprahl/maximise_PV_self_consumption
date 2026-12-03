#!/usr/bin/env python3
"""Unit tests for the daily operating window — no real API calls.

Usage: python tests/test_active_window.py
"""
import logging
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import shared  # noqa: F401  (puts solar_control on sys.path)
from active_window import ActiveWindow
from controller import Controller, ControlConfig
from fusionsolar_client import GridReading
from main import PollService, UptimeTracker

TZ = ZoneInfo("Europe/Madrid")
DAY = (2026, 12, 3)


def at(hh: int, mm: int, day_offset: int = 0) -> datetime:
    """Plant local time on the test day, as an aware datetime."""
    return datetime(*DAY, hh, mm, tzinfo=TZ) + timedelta(days=day_offset)


class FakeMeross:
    def __init__(self, on: bool = False):
        self.on = on
        self.turn_on_calls = 0
        self.turn_off_calls = 0

    async def get_state(self) -> bool:
        return self.on

    async def turn_on(self) -> None:
        self.turn_on_calls += 1
        self.on = True

    async def turn_off(self) -> None:
        self.turn_off_calls += 1
        self.on = False


class FakeFusionSolar:
    def __init__(self, power_kw: float = 0.0):
        self.power_kw = power_kw
        self.calls = 0

    async def get_grid_reading(self) -> GridReading:
        self.calls += 1
        return GridReading(power_kw=self.power_kw, timestamp=datetime.now(timezone.utc), is_stale=False)


class ActiveWindowTest(unittest.TestCase):
    def setUp(self):
        self.window = ActiveWindow("06:00", "22:00", "Europe/Madrid")

    def test_is_active(self):
        self.assertTrue(self.window.is_active(at(6, 0)))
        self.assertTrue(self.window.is_active(at(21, 59)))
        self.assertFalse(self.window.is_active(at(22, 0)))
        self.assertFalse(self.window.is_active(at(3, 0)))
        self.assertFalse(self.window.is_active(at(5, 59)))

    def test_accepts_utc_input(self):
        # 05:30 UTC = 06:30 Madrid in winter
        self.assertTrue(self.window.is_active(datetime(*DAY, 5, 30, tzinfo=timezone.utc)))

    def test_next_start(self):
        self.assertEqual(self.window.next_start(at(3, 0)), at(6, 0))
        self.assertEqual(self.window.next_start(at(22, 0)), at(6, 0, day_offset=1))

    def test_window_across_midnight(self):
        w = ActiveWindow("22:00", "04:00", "Europe/Madrid")
        self.assertTrue(w.is_active(at(23, 0)))
        self.assertTrue(w.is_active(at(3, 0)))
        self.assertFalse(w.is_active(at(12, 0)))


class PollServiceTest(unittest.IsolatedAsyncioTestCase):
    def make_service(self, meross, fs, window=True, hysteresis=2):
        self.controller = Controller(
            meross, ControlConfig(turn_on_threshold_kw=1.0, turn_off_threshold_kw=-0.1, hysteresis_count=hysteresis)
        )
        return PollService(
            fs, meross, self.controller, UptimeTracker(), poll_interval_seconds=300,
            window=ActiveWindow("06:00", "22:00", "Europe/Madrid") if window else None,
        )

    async def test_poll_inside_window(self):
        meross, fs = FakeMeross(), FakeFusionSolar(0.5)
        service = self.make_service(meross, fs)
        next_at = await service.step(at(6, 0))
        self.assertEqual(fs.calls, 1)
        self.assertEqual(next_at, at(6, 5))
        self.assertFalse(service.quiet)

    async def test_next_poll_capped_at_window_end(self):
        meross, fs = FakeMeross(), FakeFusionSolar(0.5)
        service = self.make_service(meross, fs)
        self.assertEqual(await service.step(at(21, 59)), at(22, 0))

    async def test_transition_to_quiet_turns_off_once(self):
        meross, fs = FakeMeross(on=True), FakeFusionSolar(0.5)  # 0.5 kW: neither on nor off threshold
        service = self.make_service(meross, fs)

        await service.step(at(21, 59))
        self.assertEqual(fs.calls, 1)
        self.assertTrue(meross.on)

        with self.assertLogs("main", level="INFO") as logs:
            wake = await service.step(at(22, 0))
        self.assertEqual(meross.turn_off_calls, 1)
        self.assertFalse(meross.on)
        self.assertEqual(fs.calls, 1)  # no FusionSolar call in quiet period
        self.assertEqual(wake, at(6, 0, day_offset=1))
        self.assertTrue(service.quiet)
        self.assertTrue(any("quiet period" in line for line in logs.output))

        # Switched on by hand at night: left alone, no FusionSolar call
        meross.on = True
        wake = await service.step(at(3, 0, day_offset=1))
        self.assertEqual(meross.turn_off_calls, 1)
        self.assertTrue(meross.on)
        self.assertEqual(fs.calls, 1)
        self.assertEqual(wake, at(6, 0, day_offset=1))

    async def test_restart_at_3am_with_plug_on(self):
        meross, fs = FakeMeross(on=True), FakeFusionSolar(-2.0)  # importing: would turn off if polled
        service = self.make_service(meross, fs)

        with self.assertLogs("main", level="INFO") as logs:
            wake = await service.step(at(3, 0))
        self.assertEqual(wake, at(6, 0))
        self.assertEqual(fs.calls, 0)
        self.assertEqual(meross.turn_off_calls, 0)
        self.assertEqual(meross.turn_on_calls, 0)
        self.assertTrue(meross.on)
        self.assertTrue(service.quiet)
        self.assertTrue(any("sleeping until" in line for line in logs.output))

    async def test_hysteresis_reset_at_window_start(self):
        meross, fs = FakeMeross(on=False), FakeFusionSolar(2.0)  # above turn-on threshold
        service = self.make_service(meross, fs, hysteresis=2)

        await service.step(at(21, 55))  # 1/2 hysteresis
        self.assertEqual(self.controller._above_count, 1)
        await service.step(at(22, 0))   # quiet

        with self.assertLogs("main", level="INFO") as logs:
            await service.step(at(6, 0, day_offset=1))
        # Without the reset this would be 2/2 and the boiler would turn on.
        self.assertEqual(self.controller._above_count, 1)
        self.assertEqual(meross.turn_on_calls, 0)
        self.assertFalse(service.quiet)
        self.assertTrue(any("Operating window started" in line for line in logs.output))

    async def test_no_window_runs_around_the_clock(self):
        meross, fs = FakeMeross(on=True), FakeFusionSolar(0.5)
        service = self.make_service(meross, fs, window=False)
        next_at = await service.step(at(3, 0))
        self.assertEqual(fs.calls, 1)
        self.assertEqual(next_at, at(3, 5))
        self.assertFalse(service.quiet)


if __name__ == "__main__":
    logging.getLogger().setLevel(logging.CRITICAL)
    unittest.main(verbosity=2)
