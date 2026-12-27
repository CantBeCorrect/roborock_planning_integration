"""Shared state for the V9 cycle configuration entities."""

from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import Entity

from .const import SIGNAL_CLEANING_CYCLE
from .cycle import CONF_CYCLE, CleaningCycle


class CycleControl(Entity):
    """Read and write the same cycle configuration as the options flow."""

    _attr_should_poll = False

    def __init__(self, entry):
        self._entry = entry
        self._signal = SIGNAL_CLEANING_CYCLE.format(entry.entry_id)
        self.entity_id = f"{self._domain}.{self._attr_unique_id}"

    @property
    def _settings(self):
        return self._entry.options.get(CONF_CYCLE, {})

    @property
    def _cycle(self):
        return CleaningCycle(self._settings)

    @property
    def _edit_day(self):
        return min(self._settings.get("edit_day", 1), len(self._cycle.programs))

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )

    @callback
    def _update_cycle(self, **changes):
        options = {
            **self._entry.options,
            CONF_CYCLE: {**self._settings, **changes},
        }
        if self.hass.config_entries.async_update_entry(self._entry, options=options):
            async_dispatcher_send(self.hass, self._signal)

    @callback
    def _update_anchor(self, **changes):
        self._update_cycle(anchor={**self._settings.get("anchor", {}), **changes})
