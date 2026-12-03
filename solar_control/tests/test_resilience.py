#!/usr/bin/env python3
"""Unit tests for timeouts and the watchdog — no real API calls.

Usage: python tests/test_resilience.py
"""
import asyncio
import logging
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import shared  # noqa: F401  (puts solar_control on sys.path)
import fusionsolar_client
from active_window import ActiveWindow
from controller import Controller, ControlConfig
from fusionsolar_client import FusionSolarClientWrapper, GridReading
from main import PollService, UptimeTracker, watchdog_check
from meross_client import MerossClientWrapper

TZ = ZoneInfo("Europe/Madrid")


def at(hh: int, mm: int, day_offset: int = 0) -> datetime:
    return datetime(2026, 12, 3, hh, mm, tzinfo=TZ) + timedelta(days=day_offset)


class FakeFusionSolarClient:
    """Stands in for fusion_solar_py's FusionSolarClient. get_plant_ids hangs while `hang` is set."""

    instances = 0
    hang = False
    release = threading.Event()

    def __init__(self, *args, **kwargs):
        FakeFusionSolarClient.instances += 1

    def is_session_active(self):
        return True

    def keep_alive(self):
        return ""

    def get_cookies(self):
        return {}

    def get_plant_ids(self):
        if FakeFusionSolarClient.hang:
            FakeFusionSolarClient.release.wait(timeout=10)  # simulates a socket read that never returns
        return ["plant-1"]

    def get_plant_stats(self, plant_id):
        return {}

    def get_last_plant_data(self, stats):
        now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
        return {"meterActivePower": {"value": -2.0, "time": now}}  # 2 kW surplus


class FakeMerossDevice:
    def __init__(self):
        self.on = False
        self.hang_turn_on = False

    def is_on(self, channel=0):
        return self.on

    async def async_turn_on(self, channel=0):
        if self.hang_turn_on:
            await asyncio.sleep(3600)
        self.on = True

    async def async_turn_off(self, channel=0):
        self.on = False


class FakeMeross:
    on = False

    async def get_state(self):
        return self.on

    async def turn_on(self):
        self.on = True

    async def turn_off(self):
        self.on = False


class FailingFusionSolar:
    current_call = "get_plant_ids"

    async def get_grid_reading(self):
        raise RuntimeError("network unreachable")

    def reset_session(self):
        pass


def make_service(fs, meross, window=None, cycle_timeout=0.5):
    controller = Controller(meross, ControlConfig(turn_on_threshold_kw=1.0, turn_off_threshold_kw=-0.1, hysteresis_count=1))
    return PollService(fs, meross, controller, UptimeTracker(), poll_interval_seconds=300,
                       window=window, cycle_timeout_seconds=cycle_timeout)


class HangingCallTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patches = [
            mock.patch.object(fusionsolar_client, "FusionSolarClient", FakeFusionSolarClient),
            mock.patch.object(fusionsolar_client, "SESSION_CACHE_PATH", Path(tmp.name) / "session_cache.json"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        FakeFusionSolarClient.instances = 0
        FakeFusionSolarClient.hang = False
        FakeFusionSolarClient.release.clear()

    async def test_hanging_fusionsolar_call(self):
        fs = FusionSolarClientWrapper("u", "p", "uni001eu5", 0, stale_minutes=10)
        meross = FakeMeross()
        service = make_service(fs, meross, cycle_timeout=0.3)

        FakeFusionSolarClient.hang = True
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with self.assertLogs("main", level="WARNING") as logs:
            await service.step(datetime.now(timezone.utc))
        self.assertLess(loop.time() - t0, 2)  # aborted after the cycle timeout, not hung
        self.assertTrue(any("timed out" in l and "FusionSolar get_plant_ids" in l for l in logs.output), logs.output)
        self.assertIsNone(fs._client)  # session discarded
        self.assertIsNone(service.last_success)
        self.assertEqual(service.last_failed_call, "FusionSolar get_plant_ids")

        # Network back: next cycle builds a fresh session and works normally
        FakeFusionSolarClient.hang = False
        FakeFusionSolarClient.release.set()
        await service.step(datetime.now(timezone.utc))
        self.assertIsNotNone(service.last_success)
        self.assertEqual(FakeFusionSolarClient.instances, 2)
        self.assertAlmostEqual(service.last_reading.power_kw, 2.0)
        self.assertTrue(meross.on)  # surplus → boiler on, control logic unchanged

    async def test_hanging_meross_call(self):
        FakeFusionSolarClient.release.set()
        fs = FusionSolarClientWrapper("u", "p", "uni001eu5", 0, stale_minutes=10)
        meross = MerossClientWrapper("e", "p", "Boiler", call_timeout=0.1)
        device = FakeMerossDevice()
        meross._device = device
        service = make_service(fs, meross, cycle_timeout=2)

        device.hang_turn_on = True
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with self.assertLogs(level="WARNING") as logs:
            await service.step(datetime.now(timezone.utc))
        self.assertLess(loop.time() - t0, 1)
        self.assertTrue(any("turn_on timed out" in l for l in logs.output), logs.output)
        self.assertIsNone(service.last_success)
        self.assertFalse(device.on)

        device.hang_turn_on = False
        await service.step(datetime.now(timezone.utc))
        self.assertIsNotNone(service.last_success)
        self.assertTrue(device.on)


class WatchdogTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.exit_codes = []

    def check(self, service, now):
        watchdog_check(service, now, exit_fn=self.exit_codes.append)

    async def test_exit_after_10_minutes_without_success(self):
        service = make_service(FailingFusionSolar(), FakeMeross())
        t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        with self.assertLogs("main", level="ERROR"):
            for minute in range(0, 10, 5):
                await service.step(t0 + timedelta(minutes=minute))

        self.check(service, t0 + timedelta(minutes=9, seconds=59))
        self.assertEqual(self.exit_codes, [])

        with self.assertLogs("main", level="ERROR") as logs:
            self.check(service, t0 + timedelta(minutes=10, seconds=30))
        self.assertEqual(self.exit_codes, [1])
        self.assertTrue(any("Watchdog" in l and "get_plant_ids" in l for l in logs.output), logs.output)

    async def test_success_resets_watchdog(self):
        meross = FakeMeross()

        class OkFusionSolar(FailingFusionSolar):
            async def get_grid_reading(self):
                return GridReading(power_kw=0.0, timestamp=datetime.now(timezone.utc), is_stale=False)

        service = make_service(OkFusionSolar(), meross)
        t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        await service.step(t0)
        await service.step(t0 + timedelta(minutes=8))
        self.check(service, t0 + timedelta(minutes=15))
        self.assertEqual(self.exit_codes, [])

    async def test_no_exit_in_quiet_period(self):
        window = ActiveWindow("06:00", "22:00", "Europe/Madrid")
        service = make_service(FailingFusionSolar(), FakeMeross(), window=window)
        with self.assertLogs("main", level="INFO"):
            await service.step(at(21, 50))  # fails
            await service.step(at(22, 0))   # quiet period starts

        self.check(service, at(3, 0, day_offset=1))
        self.check(service, at(5, 59, day_offset=1))
        self.assertEqual(self.exit_codes, [])

        # After waking up, the 10 minutes count from the window start, not from last night
        with self.assertLogs("main", level="INFO"):
            await service.step(at(6, 0, day_offset=1))
        self.check(service, at(6, 9, day_offset=1))
        self.assertEqual(self.exit_codes, [])
        with self.assertLogs("main", level="ERROR"):
            self.check(service, at(6, 11, day_offset=1))
        self.assertEqual(self.exit_codes, [1])

    async def test_no_exit_when_started_in_quiet_period(self):
        window = ActiveWindow("06:00", "22:00", "Europe/Madrid")
        service = make_service(FailingFusionSolar(), FakeMeross(), window=window)
        with self.assertLogs("main", level="INFO"):
            await service.step(at(3, 0))
        self.check(service, at(5, 30))
        self.assertEqual(self.exit_codes, [])


if __name__ == "__main__":
    logging.getLogger().setLevel(logging.CRITICAL)
    unittest.main(verbosity=2)
