"""Request fresh map frames between the core integration's own refreshes."""

import asyncio
from collections.abc import Callable

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.exceptions import HomeAssistantError
from roborock.exceptions import RoborockException

from .const import LOGGER
from .native import NativeTransport

_REFRESH_SECONDS = 2
_RETRY_SECONDS = 10
_REQUEST_TIMEOUT = 5


async def refresh_live_map_while_moving(
    resolve_coordinator: Callable[[], RoborockDataUpdateCoordinator],
) -> None:
    """Keep one LAN map request in flight per enabled device."""
    delay = _REFRESH_SECONDS
    while True:
        await asyncio.sleep(delay)
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                await NativeTransport(resolve_coordinator()).refresh_live_map()
        except (HomeAssistantError, RoborockException, TimeoutError, ValueError) as err:
            delay = _RETRY_SECONDS
            LOGGER.debug("Live map refresh skipped: %s", type(err).__name__)
        else:
            delay = _REFRESH_SECONDS
