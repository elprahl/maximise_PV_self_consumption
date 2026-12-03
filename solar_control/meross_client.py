import asyncio
import logging
from typing import Optional

from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager
from meross_iot.model.enums import OnlineStatus

logger = logging.getLogger(__name__)

# Upper bound for a single Meross call (get_state, turn_on, turn_off)
CALL_TIMEOUT_SECONDS = 30


class MerossTimeoutError(Exception):
    """A Meross call exceeded its time limit (distinct from the poll-cycle timeout)."""


class MerossClientWrapper:
    def __init__(
        self, email: str, password: str, device_name: str, call_timeout: float = CALL_TIMEOUT_SECONDS
    ):
        self._email = email
        self._password = password
        self._device_name = device_name
        self._http_client: Optional[MerossHttpClient] = None
        self._manager: Optional[MerossManager] = None
        self._device = None
        self._call_timeout = call_timeout

    async def _with_timeout(self, name: str, coro):
        try:
            return await asyncio.wait_for(coro, self._call_timeout)
        except asyncio.TimeoutError:
            logger.warning("Meross call %s timed out after %ss", name, self._call_timeout)
            raise MerossTimeoutError(f"Meross {name} timed out after {self._call_timeout}s") from None

    async def connect(self) -> None:
        self._http_client = await MerossHttpClient.async_from_user_password(
            api_base_url="https://iotx-eu.meross.com",
            email=self._email,
            password=self._password,
        )
        self._manager = MerossManager(http_client=self._http_client)
        await self._manager.async_init()
        await self._manager.async_device_discovery()

        devices = self._manager.find_devices(device_name=self._device_name)
        if not devices:
            raise RuntimeError(f"Meross device '{self._device_name}' not found")
        self._device = devices[0]
        await self._device.async_update()
        logger.info("Connected to Meross device '%s'", self._device_name)

    async def disconnect(self) -> None:
        if self._manager:
            self._manager.close()
        if self._http_client:
            await self._http_client.async_logout()

    async def get_state(self) -> bool:
        return await self._with_timeout("get_state", self._get_state())

    async def turn_on(self) -> None:
        await self._with_timeout("turn_on", self._turn_on())

    async def turn_off(self) -> None:
        await self._with_timeout("turn_off", self._turn_off())

    async def _get_state(self) -> bool:
        if self._device is None:
            raise RuntimeError("Not connected")
        return self._device.is_on(channel=0)

    async def _turn_on(self) -> None:
        if self._device is None:
            raise RuntimeError("Not connected")
        current = await self._get_state()
        if current:
            logger.debug("Plug already ON, skipping redundant call")
            return
        await self._device.async_turn_on(channel=0)
        logger.info("Plug turned ON")

    async def _turn_off(self) -> None:
        if self._device is None:
            raise RuntimeError("Not connected")
        current = await self._get_state()
        if not current:
            logger.debug("Plug already OFF, skipping redundant call")
            return
        await self._device.async_turn_off(channel=0)
        logger.info("Plug turned OFF")
