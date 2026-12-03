#!/usr/bin/env python3
"""Standalone connection test for FusionSolar.

Usage: python tests/test_fusionsolar.py
"""
import asyncio
import logging
import sys
import traceback
from datetime import datetime, timezone

from shared import load_config, setup_logging
from fusionsolar_client import FusionSolarClientWrapper, SESSION_CACHE_PATH
from fusion_solar_py.client import FusionSolarClient


def main() -> int:
    setup_logging()
    # Enable DEBUG so we see all library-level HTTP activity
    logging.getLogger("fusion_solar_py").setLevel(logging.DEBUG)
    logging.getLogger("fusionsolar_client").setLevel(logging.DEBUG)

    try:
        cfg = load_config()
    except FileNotFoundError:
        print("ERROR: config.yaml not found — copy config.example.yaml and fill in credentials")
        return 1

    print(f"subdomain:  {cfg.fusionsolar.subdomain}")
    print(f"username:   {cfg.fusionsolar.username}")

    cache_existed = SESSION_CACHE_PATH.exists()
    print(f"Session cache present before test: {cache_existed}")

    client = FusionSolarClientWrapper(
        username=cfg.fusionsolar.username,
        password=cfg.fusionsolar.password,
        subdomain=cfg.fusionsolar.subdomain,
        plant_index=cfg.fusionsolar.plant_index,
        stale_minutes=cfg.control.stale_data_threshold_minutes,
        timezone_name=cfg.fusionsolar.timezone,
    )

    try:
        reading = asyncio.run(client.get_grid_reading())
    except Exception as e:
        msg = str(e)
        if "captcha" in msg.lower():
            print(f"ERROR: CAPTCHA required — delete {SESSION_CACHE_PATH} and retry")
        else:
            print(f"ERROR: {e}")
            traceback.print_exc()
        return 1

    # Print raw plant fields so we can confirm the gridPower key name
    try:
        inner = client._client
        plant_ids = inner.get_plant_ids()
        plant_stats = inner.get_plant_stats(plant_ids[cfg.fusionsolar.plant_index])
        raw = inner.get_last_plant_data(plant_stats)
        print("\n--- raw plant fields ---")
        for k, v in raw.items():
            print(f"  {k}: {v}")
        print("------------------------\n")
    except Exception as e:
        print(f"WARNING: could not fetch raw fields: {e}")

    cache_used = cache_existed and SESSION_CACHE_PATH.exists()
    print(f"Session source: {'cached' if cache_used else 'fresh login'}")
    print(f"power_kw:   {reading.power_kw:+.3f} kW")
    print(f"timestamp:  {reading.timestamp.isoformat()}")
    age_min = (datetime.now(tz=timezone.utc) - reading.timestamp).total_seconds() / 60
    print(f"age:        {age_min:.1f} min")
    print(f"is_stale:   {reading.is_stale}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
