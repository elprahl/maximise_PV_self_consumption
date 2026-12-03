import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fusion_solar_py.client import FusionSolarClient

logger = logging.getLogger(__name__)

SESSION_CACHE_PATH = Path(__file__).parent / "session_cache.json"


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

    def _ensure_session(self) -> tuple[FusionSolarClient, bool]:
        """Return (client, used_cache). Re-login only when cache is missing or session inactive."""
        if self._client is not None:
            try:
                if self._client.is_session_active():
                    return self._client, True
            except Exception:
                pass

        cache = self._load_session_cache()
        if cache:
            client = FusionSolarClient(
                self._username,
                self._password,
                huawei_subdomain=self._subdomain,
                cookies=cache,
            )
            try:
                if client.is_session_active():
                    # Restoring from cookies skips _configure_session(), so the
                    # roarand CSRF header is missing. keep_alive() re-fetches it.
                    client.keep_alive()
                    self._client = client
                    logger.debug("Reused cached session")
                    return self._client, True
            except Exception:
                logger.debug("Cached session invalid, re-logging in")

        logger.info("Logging in to FusionSolar")
        self._client = FusionSolarClient(
            self._username,
            self._password,
            huawei_subdomain=self._subdomain,
        )
        self._save_session_cache()
        return self._client, False

    def get_grid_reading(self) -> GridReading:
        client, from_cache = self._ensure_session()
        logger.debug("Session source: %s", "cache" if from_cache else "fresh login")

        plant_ids = client.get_plant_ids()
        plant_id = plant_ids[self._plant_index]
        plant_stats = client.get_plant_stats(plant_id)
        raw = client.get_last_plant_data(plant_stats)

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
