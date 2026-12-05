"""Expose the explicitly selected historical route through Home Assistant."""

from homeassistant.components.image import ImageEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import SIGNAL_HISTORICAL_ROUTE


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([HistoricalRouteImage(hass, entry)])


class HistoricalRouteImage(ImageEntity):
    """Show an archived route on its own map, including any transit it records."""

    _attr_name = "Roborock Intelligent Cleaning historical route"
    _attr_content_type = "image/png"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass, entry):
        super().__init__(hass)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_historical_route"

    @property
    def available(self):
        return self._entry.runtime_data.historical_route is not None

    @property
    def extra_state_attributes(self):
        if route := self._entry.runtime_data.historical_route:
            return {
                "record_id": route.record_id,
                "path_points": route.path_points,
                "mop_path_points": route.mop_path_points,
                "map_index": route.map_index,
            }
        return None

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_HISTORICAL_ROUTE.format(self._entry.entry_id),
                self._route_changed,
            )
        )
        self._route_changed()

    @callback
    def _route_changed(self):
        if route := self._entry.runtime_data.historical_route:
            self._attr_image_last_updated = route.updated_at
            self.async_write_ha_state()

    async def async_image(self):
        if route := self._entry.runtime_data.historical_route:
            return route.png
        return None
