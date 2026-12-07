"""Expose the V9 morning opening time as a writable entity."""

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util.dt import parse_time

from .const import CONF_V9_FLOOR, DEFAULT_MORNING_START, V9_EARLIEST_START_ID


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.options.get(CONF_V9_FLOOR):
        async_add_entities([EarliestStart()])


class EarliestStart(TimeEntity, RestoreEntity):
    """Restore the local morning opening time across Home Assistant restarts."""

    _attr_name = "RR Earliest start"
    _attr_unique_id = V9_EARLIEST_START_ID
    _attr_native_value = DEFAULT_MORNING_START
    _attr_should_poll = False

    def __init__(self):
        self.entity_id = f"time.{V9_EARLIEST_START_ID}"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if (previous := await self.async_get_last_state()) is not None:
            self._attr_native_value = parse_time(previous.state) or DEFAULT_MORNING_START

    async def async_set_value(self, value: time) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
