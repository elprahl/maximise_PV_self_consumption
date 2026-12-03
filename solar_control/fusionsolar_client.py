import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import fusion_solar_py.client as _fs_client_module
import requests
from fusion_solar_py.client import FusionSolarClient

logger = logging.getLogger(__name__)

SESSION_CACHE_PATH = Path(__file__).parent / "session_cache.json"

# (connect, read) timeout for every HTTP request fusion_solar_py makes.
# requests has no timeout by default, so a dropped connection could block forever.
REQUEST_TIMEOUT = (10, 30)


class TimeoutSession(requests.Session):
    def request(self, *args, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = REQUEST_TIMEOUT
        return super().request(*args, **kwargs)


class _RequestsWithTimeout:
    """Stand-in for the requests module inside fusion_solar_py: same API, timed sessions."""

    Session = TimeoutSession

    def __getattr__(self, name):
        return getattr(requests, name)


# fusion_solar_py creates its sessions via requests.Session() (constructor and re-login),
# so swapping the module reference there gives every session a default timeout.
_fs_client_module.requests = _RequestsWithTimeout()


@dataclass
class GridReading:
    power_kw: float
    timestamp: datetime
    is_stale: bool


class FusionSolarClientWrapper:
    def __init__(
        self,
        username: str,
        password: str,
        subdomain: str,
        plant_index: int,
        stale_minutes: int,
        timezone_name: str = "Europe/Madrid",
    ):
        self._username = username
        self._password = password
        self._subdomain = subdomain
        self._plant_index = plant_index
        self._stale_minutes = stale_minutes
        # FusionSolar reports timestamps in the plant's local time, without offset.
        self._plant_tz = ZoneInfo(timezone_name)
        self._client: FusionSolarClient | None = None
        # Name of the FusionSolar call in flight, for timeout/watchdog logs
        self.current_call: str | None = None

    def _load_session_cache(self) -> dict | None:
        if SESSION_CACHE_PATH.exists():
            try:
                return json.loads(SESSION_CACHE_PATH.read_text())
            except Exception:
                return None
        return None

    def _save_session_cache(self) -> None:
        try:
            SESSION_CACHE_PATH.write_text(json.dumps(self._client.get_cookies()))
        except Exception as e:
            logger.warning("Failed to save session cache: %s", e)

    def reset_session(self) -> None:
        """Drop the in-memory client so the next cycle builds a fresh session.

        session_cache.json is kept; it is re-validated before use.
        """
        if self._client is not None:
            logger.warning("Discarding FusionSolar session; next cycle starts a fresh one")
        self._client = None

    async def _call(self, name: str, fn, *args, **kwargs):
        """Run a blocking FusionSolar call in a worker thread so the event loop stays free."""
        self.current_call = name
        result = await asyncio.to_thread(fn, *args, **kwargs)
        self.current_call = None
        return result

    async def _ensure_session(self) -> tuple[FusionSolarClient, bool]:
        """Return (client, used_cache). Re-login only when cache is missing or session inactive."""
        if self._client is not None:
            try:
                if await self._call("is_session_active", self._client.is_session_active):
                    return self._client, True
            except Exception:
                pass

        cache = self._load_session_cache()
        if cache:
            client = await self._call(
                "FusionSolarClient(cookies)",
                FusionSolarClient,
                self._username,
                self._password,
                huawei_subdomain=self._subdomain,
                cookies=cache,
            )
            try:
                if await self._call("is_session_active", client.is_session_active):
                    # Restoring from cookies skips _configure_session(), so the
                    # roarand CSRF header is missing. keep_alive() re-fetches it.
                    await self._call("keep_alive", client.keep_alive)
                    self._client = client
                    logger.debug("Reused cached session")
                    return self._client, True
            except Exception:
                logger.debug("Cached session invalid, re-logging in")

        logger.info("Logging in to FusionSolar")
        self._client = await self._call(
            "FusionSolarClient(login)",
            FusionSolarClient,
            self._username,
            self._password,
            huawei_subdomain=self._subdomain,
        )
        self._save_session_cache()
        return self._client, False

    async def get_grid_reading(self) -> GridReading:
        self.current_call = None
        try:
            return await self._get_grid_reading()
        except (requests.RequestException, OSError) as e:
            logger.warning("FusionSolar network error in %s: %s", self.current_call or "?", e)
            self.reset_session()
            raise

    async def _get_grid_reading(self) -> GridReading:
        client, from_cache = await self._ensure_session()
        logger.debug("Session source: %s", "cache" if from_cache else "fresh login")

        plant_ids = await self._call("get_plant_ids", client.get_plant_ids)
        plant_id = plant_ids[self._plant_index]
        plant_stats = await self._call("get_plant_stats", client.get_plant_stats, plant_id)
        raw = await self._call("get_last_plant_data", client.get_last_plant_data, plant_stats)

        # meterActivePower: negative = exporting surplus, positive = importing deficit.
        # We negate so our internal convention is: positive = surplus, negative = deficit.
        grid_entry = raw.get("meterActivePower", {})
        if isinstance(grid_entry, dict):
            raw_value = grid_entry.get("value")
            grid_power = -(raw_value) if raw_value is not None else 0.0
            ts_str = grid_entry.get("time")
        else:
            grid_power = 0.0
            ts_str = None

        if ts_str:
            try:
                ts = (
                    datetime.strptime(ts_str, "%Y-%m-%d %H:%M")
                    .replace(tzinfo=self._plant_tz)
                    .astimezone(timezone.utc)
                )
            except ValueError:
                ts = datetime.now(tz=timezone.utc)
        else:
            ts = datetime.now(tz=timezone.utc)

        age_minutes = (datetime.now(tz=timezone.utc) - ts).total_seconds() / 60
        is_stale = age_minutes > self._stale_minutes
        if is_stale:
            logger.warning(
                "FusionSolar data is stale (age=%.1f min, threshold=%d min)",
                age_minutes, self._stale_minutes,
            )

        self._save_session_cache()
        return GridReading(power_kw=grid_power, timestamp=ts, is_stale=is_stale)
