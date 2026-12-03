import logging
import sys
from pathlib import Path

# Ensure the solar_control package is importable from the tests directory
sys.path.insert(0, str(Path(__file__).parent.parent))

from config import AppConfig, load_config as _load_config


def load_config() -> AppConfig:
    return _load_config(Path(__file__).parent.parent / "config.yaml")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        # Replace the handler meross_iot installs via basicConfig() on import.
        force=True,
    )
