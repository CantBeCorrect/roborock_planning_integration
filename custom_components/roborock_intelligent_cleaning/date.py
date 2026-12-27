"""Expose the V9 fixed cycle start date."""

from datetime import date

from homeassistant.components.date import DateEntity
from homeassistant.util import dt as dt_util

from .const import CONF_V9_FLOOR
from .cycle_controls import CycleControl


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.options.get(CONF_V9_FLOOR):
        async_add_entities([CycleStartDate(entry)])


class CycleStartDate(CycleControl, DateEntity):
    _domain = "date"
    _attr_unique_id = "rr_cycle_start_date"
    _attr_name = "RR Cycle start date"

    @property
    def native_value(self):
        value = self._cycle.anchor.get("date")
        return date.fromisoformat(value) if value else dt_util.now().date()

    async def async_set_value(self, value):
        self._update_anchor(date=value.isoformat())
