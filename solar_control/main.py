import asyncio
import logging
import logging.handlers
import sys
from datetime import datetime, date, timezone, timedelta
from pathlib import Path
from typing import Optional

from config import load_config
from controller import Controller, ControlConfig as _CtrlCfg
from fusionsolar_client import FusionSolarClientWrapper, GridReading
from meross_client import MerossClientWrapper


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


async def run() -> None:
    setup_logging()
    logger = logging.getLogger("main")

    cfg = load_config()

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

    last_reading: Optional[GridReading] = None
    next_poll_at: datetime = datetime.now(tz=timezone.utc)

    async def poll_task() -> None:
        nonlocal last_reading, next_poll_at
        while True:
            wait = (next_poll_at - datetime.now(tz=timezone.utc)).total_seconds()
            if wait > 0:
                await asyncio.sleep(wait)

            try:
                state_before = await meross.get_state()
                reading = fs.get_grid_reading()
                last_reading = reading
                await controller.process(reading)
                state_after = await meross.get_state()

                if state_after and not state_before:
                    uptime.mark_on()
                elif not state_after and state_before:
                    uptime.mark_off()

                age_min = (datetime.now(tz=timezone.utc) - reading.timestamp).total_seconds() / 60
                logger.info(
                    "grid=%+.2fkW (age=%.0fmin) | boiler=%s→%s | uptime=%s",
                    reading.power_kw, age_min,
                    "ON" if state_before else "OFF",
                    "ON" if state_after else "OFF",
                    uptime.format(),
                )
            except Exception as e:
                if "captcha" in str(e).lower():
                    logger.error("CAPTCHA required — delete session_cache.json and restart")
                else:
                    logger.error("Cycle error: %s", e)

            next_poll_at = datetime.now(tz=timezone.utc) + timedelta(
                seconds=cfg.control.poll_interval_seconds
            )

    async def status_task() -> None:
        while True:
            await asyncio.sleep(60)
            now = datetime.now(tz=timezone.utc)
            remaining = max(0, int((next_poll_at - now).total_seconds()))
            state = await meross.get_state()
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
