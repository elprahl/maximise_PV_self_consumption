#!/usr/bin/env python3
"""Standalone toggle test for Meross MSS310.

Usage: python tests/test_meross.py
"""
import asyncio
import sys

from shared import load_config, setup_logging
from meross_client import MerossClientWrapper


async def main() -> int:
    setup_logging()

    try:
        cfg = load_config()
    except FileNotFoundError:
        print("ERROR: config.yaml not found — copy config.example.yaml and fill in credentials")
        return 1

    client = MerossClientWrapper(
        email=cfg.meross.email,
        password=cfg.meross.password,
        device_name=cfg.meross.device_name,
    )

    try:
        await client.connect()
    except Exception as e:
        print(f"ERROR connecting to Meross: {e}")
        return 1

    try:
        original = await client.get_state()
        print(f"State before: {'ON' if original else 'OFF'}")

        for i in range(1, 4):
            print(f"\n--- cycle {i}/3 ---")
            print("Turning ON...")
            await client.turn_on()
            await asyncio.sleep(10)
            print(f"State: {'ON' if await client.get_state() else 'OFF'}")

            print("Turning OFF...")
            await client.turn_off()
            await asyncio.sleep(10)
            print(f"State: {'ON' if await client.get_state() else 'OFF'}")

        print(f"\nRestoring: {'ON' if original else 'OFF'}")
        if original:
            await client.turn_on()
        else:
            await client.turn_off()
        print(f"State final: {'ON' if await client.get_state() else 'OFF'}")
    except Exception as e:
        print(f"ERROR during toggle test: {e}")
        return 1
    finally:
        await client.disconnect()

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
