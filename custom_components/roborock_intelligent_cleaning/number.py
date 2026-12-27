"""Expose the V9 cycle length, editing day, and monthly start day."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_V9_FLOOR
from .cycle import MAX_CYCLE_DAYS
from .cycle_controls import CycleControl


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.options.get(CONF_V9_FLOOR):
        async_add_entities([CycleLength(entry), CycleEditDay(entry), CycleMonthDay(entry)])


class CycleNumber(CycleControl, NumberEntity):
    _domain = "number"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_step = 1

    async def async_set_native_value(self, value):
        if not float(value).is_integer() or not 1 <= value <= self.native_max_value:
            raise HomeAssistantError("Choose a whole number within the displayed range.")
        self._set_value(int(value))


class CycleLength(CycleNumber):
    _attr_unique_id = "rr_cycle_length"
    _attr_name = "RR Cycle length"
    _attr_native_max_value = MAX_CYCLE_DAYS

    @property
    def native_value(self):
        return len(self._cycle.programs)

    def _set_value(self, value):
        self._update_cycle(programs=self._cycle.resize(value), edit_day=min(self._edit_day, value))


class CycleEditDay(CycleNumber):
    _attr_unique_id = "rr_cycle_edit_day"
    _attr_name = "RR Cycle day to edit"

    @property
    def native_max_value(self):
        return len(self._cycle.programs)

    @property
    def native_value(self):
        return self._edit_day

    def _set_value(self, value):
        self._update_cycle(edit_day=value)


class CycleMonthDay(CycleNumber):
    _attr_unique_id = "rr_cycle_month_day"
    _attr_name = "RR Cycle day of month"
    _attr_native_max_value = 31

    @property
    def native_value(self):
        return self._cycle.anchor["day"]

    def _set_value(self, value):
        self._update_anchor(day=value)
