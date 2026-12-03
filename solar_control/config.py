import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv


@dataclass
class FusionSolarConfig:
    username: str
    password: str
    subdomain: str
    plant_index: int = 0
    timezone: str = "Europe/Madrid"


@dataclass
class MerossConfig:
    email: str
    password: str
    device_name: str


@dataclass
class ControlConfig:
    turn_on_threshold_kw: float
    turn_off_threshold_kw: float
    hysteresis_count: int
    poll_interval_seconds: int
    stale_data_threshold_minutes: int
    # Optional daily operating window ("HH:MM", plant local time); both unset = 24/7
    active_from: str | None = None
    active_until: str | None = None


@dataclass
class AppConfig:
    fusionsolar: FusionSolarConfig
    meross: MerossConfig
    control: ControlConfig


def _require_env(key: str) -> str:
    value = os.getenv(key)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {key}")
    return value


def load_config(path: Path | None = None) -> AppConfig:
    root = Path(__file__).parent
    load_dotenv(root / ".env")

    if path is None:
        path = root / "config.yaml"
    with open(path) as f:
        raw = yaml.safe_load(f)

    return AppConfig(
        fusionsolar=FusionSolarConfig(
            username=_require_env("FUSIONSOLAR_USERNAME"),
            password=_require_env("FUSIONSOLAR_PASSWORD"),
            subdomain=raw["fusionsolar"]["subdomain"],
            plant_index=raw["fusionsolar"].get("plant_index", 0),
            timezone=raw["fusionsolar"].get("timezone", "Europe/Madrid"),
        ),
        meross=MerossConfig(
            email=_require_env("MEROSS_EMAIL"),
            password=_require_env("MEROSS_PASSWORD"),
            device_name=raw["meross"]["device_name"],
        ),
        control=ControlConfig(**raw["control"]),
    )
