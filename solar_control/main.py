import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import time
from datetime import datetime, date, timezone, timedelta
from pathlib import Path
from typing import Optional

import requests

from active_window import ActiveWindow
from config import load_config
from controller import Controller, ControlConfig as _CtrlCfg
from fusionsolar_client import FusionSolarClientWrapper, GridReading
from meross_client import MerossClientWrapper, MerossTimeoutError

logger = logging.getLogger("main")

# Upper bound for one complete poll cycle (FusionSolar + Meross + control decision)
CYCLE_TIMEOUT_SECONDS = 60
# Exit (and let systemd restart us) after this long without a successful cycle
WATCHDOG_TIMEOUT = timedelta(minutes=10)
WATCHDOG_CHECK_SECONDS = 30


def setup_logging() -> None:
    fmt = "[%(asctime)s] %(levelname)s %(name)s: %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # meross_iot.manager calls logging.basicConfig() at import time, which adds
    # its own stdout handler. Drop it so every message is logged only once.
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter(fmt, datefmt))
    root.addHandler(stream)

    rotating = logging.handlers.RotatingFileHandler(
        Path(__file__).parent / "solar_control.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
    )
    rotating.setFormatter(logging.Formatter(fmt, datefmt))
    root.addHandler(rotating)


class UptimeTracker:
    """Tracks total boiler ON-time for the current calendar day."""

    def __init__(self) -> None:
        self._day: date = datetime.now().date()
        self._accumulated: float = 0.0
        self._on_since: Optional[datetime] = None

    def _rollover(self) -> None:
        today = datetime.now().date()
        if today != self._day:
            self._accumulated = 0.0
            self._day = today
            # If it was on at midnight, start a new period from now
            if self._on_since is not None:
                self._on_since = datetime.now()

    def mark_on(self) -> None:
        self._rollover()
        if self._on_since is None:
            self._on_since = datetime.now()

    def mark_off(self) -> None:
        self._rollover()
        if self._on_since is not None:
            self._accumulated += (datetime.now() - self._on_since).total_seconds()
            self._on_since = None

    def total_seconds(self) -> float:
        self._rollover()
        total = self._accumulated
        if self._on_since is not None:
            total += (datetime.now() - self._on_since).total_seconds()
        return total

    def format(self) -> str:
        secs = int(self.total_seconds())
        h, rem = divmod(secs, 3600)
        m = rem // 60
        return f"{h}h {m:02d}m"


class PollService:
    """One poll cycle per step(), gated by the optional daily operating window."""

    def __init__(
        self,
        fs: FusionSolarClientWrapper,
        meross: MerossClientWrapper,
        controller: Controller,
        uptime: UptimeTracker,
        poll_interval_seconds: int,
        window: Optional[ActiveWindow] = None,
        cycle_timeout_seconds: float = CYCLE_TIMEOUT_SECONDS,
    ) -> None:
        self._fs = fs
        self._meross = meross
        self._controller = controller
        self._uptime = uptime
        self._interval = timedelta(seconds=poll_interval_seconds)
        self._window = window
        # None until the first step, then whether the last step was inside the window
        self._active: Optional[bool] = None
        self.last_reading: Optional[GridReading] = None
        self._cycle_timeout = cycle_timeout_seconds
        # Watchdog reference: last successful cycle, or the start of the current active period
        self._watch_since: Optional[datetime] = None
        self.last_success: Optional[datetime] = None
        # What the current/last cycle was doing, for timeout and watchdog logs
        self._stage = "idle"
        self.last_failed_call: Optional[str] = None

    @property
    def quiet(self) -> bool:
        return self._active is False

    async def step(self, now: datetime) -> datetime:
        """Run one cycle at `now` and return when the next one is due."""
        if self._window is None or self._window.is_active(now):
            if self._active is not True:
                self._watch_since = now
            if self._active is False:
                logger.info("Operating window started — resuming FusionSolar polling")
                self._controller.reset_hysteresis()
                # The plug may have been switched by hand during the quiet period.
                try:
                    if await self._meross.get_state():
                        self._uptime.mark_on()
                    else:
                        self._uptime.mark_off()
                except Exception as e:
                    logger.error("Cycle error: %s", e)
            self._active = True
            await self._poll(now)
            next_at = now + self._interval
            if self._window is not None:
                next_at = min(next_at, self._window.next_end(now))
            return next_at

        wake_at = self._window.next_start(now)
        wake_str = wake_at.strftime("%Y-%m-%d %H:%M")
        if self._active is None:
            # Started during the quiet period: leave the plug as it is.
            logger.info("Started outside operating window — no switching, sleeping until %s", wake_str)
        elif self._active:
            logger.info("Operating window ended — quiet period until %s", wake_str)
            try:
                if await self._meross.get_state():
                    await self._meross.turn_off()
                    self._uptime.mark_off()
                    logger.info("Boiler turned OFF for quiet period")
            except Exception as e:
                logger.error("Cycle error: %s", e)
        self._active = False
        return wake_at

    def watchdog_expired(self, now: datetime) -> bool:
        """True if the service is in its active period and no cycle succeeded for too long."""
        if self._active is not True or self._watch_since is None:
            return False  # not started yet, or quiet period
        return now - self._watch_since > WATCHDOG_TIMEOUT

    def _current_call(self) -> str:
        if self._stage == "FusionSolar":
            return f"FusionSolar {self._fs.current_call or '?'}"
        return self._stage

    async def _poll(self, now: datetime) -> None:
        try:
            await asyncio.wait_for(self._cycle(now), self._cycle_timeout)
        except asyncio.TimeoutError:
            call = self._current_call()
            self.last_failed_call = call
            logger.warning("Poll cycle timed out after %ss in %s — aborted", self._cycle_timeout, call)
            if call.startswith("FusionSolar"):
                self._fs.reset_session()
            return
        except (MerossTimeoutError, requests.Timeout) as e:
            self.last_failed_call = self._current_call()
            logger.warning("Poll cycle aborted in %s: %s", self.last_failed_call, e)
            return
        except Exception as e:
            self.last_failed_call = self._current_call()
            if "captcha" in str(e).lower():
                logger.error("CAPTCHA required — delete session_cache.json and restart")
            else:
                logger.error("Cycle error in %s: %s", self.last_failed_call, e)
            return
        self.last_success = now
        self._watch_since = now

    async def _cycle(self, now: datetime) -> None:
        self._stage = "Meross get_state"
        state_before = await self._meross.get_state()
        self._stage = "FusionSolar"
        reading = await self._fs.get_grid_reading()
        self.last_reading = reading
        self._stage = "controller.process (Meross)"
        await self._controller.process(reading)
        self._stage = "Meross get_state"
        state_after = await self._meross.get_state()
        self._stage = "idle"

        if state_after and not state_before:
            self._uptime.mark_on()
        elif not state_after and state_before:
            self._uptime.mark_off()

        age_min = (now - reading.timestamp).total_seconds() / 60
        logger.info(
            "grid=%+.2fkW (age=%.0fmin) | boiler=%s→%s | uptime=%s",
            reading.power_kw, age_min,
            "ON" if state_before else "OFF",
            "ON" if state_after else "OFF",
            self._uptime.format(),
        )


def _hard_exit(code: int) -> None:
    # os._exit: a normal exit would wait for worker threads stuck in network calls.
    logging.shutdown()
    os._exit(code)


def watchdog_check(service: PollService, now: datetime, exit_fn=_hard_exit) -> None:
    if not service.watchdog_expired(now):
        return
    last = service.last_success.isoformat(timespec="seconds") if service.last_success else "never"
    logger.error(
        "Watchdog: no successful poll cycle for more than %d min (last success: %s, last failed call: %s) — exiting with code 1",
        WATCHDOG_TIMEOUT.total_seconds() // 60, last, service.last_failed_call or "n/a",
    )
    exit_fn(1)


def start_watchdog(service: PollService) -> None:
    """Check from a separate thread, so it fires even if the event loop itself is blocked."""

    def loop() -> None:
        while True:
            time.sleep(WATCHDOG_CHECK_SECONDS)
            watchdog_check(service, datetime.now(tz=timezone.utc))

    threading.Thread(target=loop, name="watchdog", daemon=True).start()


async def run() -> None:
    setup_logging()

    cfg = load_config()

    window: Optional[ActiveWindow] = None
    if cfg.control.active_from or cfg.control.active_until:
        if not (cfg.control.active_from and cfg.control.active_until):
            raise RuntimeError("control.active_from and control.active_until must be set together")
        window = ActiveWindow(
            cfg.control.active_from, cfg.control.active_until, cfg.fusionsolar.timezone
        )

    fs = FusionSolarClientWrapper(
        username=cfg.fusionsolar.username,
        password=cfg.fusionsolar.password,
        subdomain=cfg.fusionsolar.subdomain,
        plant_index=cfg.fusionsolar.plant_index,
        stale_minutes=cfg.control.stale_data_threshold_minutes,
        timezone_name=cfg.fusionsolar.timezone,
    )

    meross = MerossClientWrapper(
        email=cfg.meross.email,
        password=cfg.meross.password,
        device_name=cfg.meross.device_name,
    )

    ctrl_cfg = _CtrlCfg(
        turn_on_threshold_kw=cfg.control.turn_on_threshold_kw,
        turn_off_threshold_kw=cfg.control.turn_off_threshold_kw,
        hysteresis_count=cfg.control.hysteresis_count,
    )
    controller = Controller(meross, ctrl_cfg)
    uptime = UptimeTracker()

    logger.info("Connecting to Meross...")
    await meross.connect()
    if await meross.get_state():
        uptime.mark_on()
    logger.info("Solar self-consumption controller started")

    service = PollService(
        fs, meross, controller, uptime, cfg.control.poll_interval_seconds, window
    )
    if window is not None:
        logger.info(
            "Operating window %s–%s (%s)",
            cfg.control.active_from, cfg.control.active_until, cfg.fusionsolar.timezone,
        )
    next_poll_at: datetime = datetime.now(tz=timezone.utc)
    start_watchdog(service)

    async def poll_task() -> None:
        nonlocal next_poll_at
        while True:
            wait = (next_poll_at - datetime.now(tz=timezone.utc)).total_seconds()
            if wait > 0:
                await asyncio.sleep(wait)
            next_poll_at = await service.step(datetime.now(tz=timezone.utc))

    async def status_task() -> None:
        while True:
            await asyncio.sleep(60)
            if service.quiet:
                continue
            now = datetime.now(tz=timezone.utc)
            remaining = max(0, int((next_poll_at - now).total_seconds()))
            try:
                state = await meross.get_state()
            except Exception as e:
                logger.warning("Status line: Meross get_state failed: %s", e)
                continue
            last_reading = service.last_reading
            grid_str = f"{last_reading.power_kw:+.3f} kW" if last_reading else "n/a"
            print(
                f"  --- {datetime.now().strftime('%H:%M')} | "
                f"next poll: {remaining}s | "
                f"grid: {grid_str} | "
                f"boiler: {'ON' if state else 'OFF'} | "
                f"uptime today: {uptime.format()}"
            )

    try:
        await asyncio.gather(poll_task(), status_task())
    finally:
        await meross.disconnect()


if __name__ == "__main__":
    asyncio.run(run())
