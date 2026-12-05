"""Expose historical and planned map snapshots through Home Assistant."""

from homeassistant.components.image import ImageEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    SIGNAL_HISTORICAL_ROUTE,
    SIGNAL_PLANNED_AREA,
    SIGNAL_REMAINING_COVERAGE,
)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            HistoricalRouteImage(hass, entry),
            PlannedAreaImage(hass, entry),
            RemainingCoverageImage(hass, entry),
        ]
    )


class MapSnapshotImage(ImageEntity):
    _attr_content_type = "image/png"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass, entry, snapshot_name, signal):
        super().__init__(hass)
        self._entry = entry
        self._snapshot_name = snapshot_name
        self._signal = signal.format(entry.entry_id)
        self._attr_unique_id = f"{entry.entry_id}_{snapshot_name}"

    @property
    def snapshot(self):
        return getattr(self._entry.runtime_data, self._snapshot_name)

    @property
    def available(self):
        return self.snapshot is not None

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self._snapshot_changed)
        )
        self._snapshot_changed()

    @callback
    def _snapshot_changed(self):
        snapshot = self.snapshot
        self._attr_image_last_updated = snapshot.updated_at if snapshot else None
        self.async_write_ha_state()

    async def async_image(self):
        if snapshot := self.snapshot:
            return snapshot.png
        return None


class HistoricalRouteImage(MapSnapshotImage):
    """Show an archived route on its own map, including any transit it records."""

    _attr_name = "Roborock Intelligent Cleaning historical route"

    def __init__(self, hass, entry):
        super().__init__(hass, entry, "historical_route", SIGNAL_HISTORICAL_ROUTE)

    @property
    def extra_state_attributes(self):
        if route := self.snapshot:
            return {
                "record_id": route.record_id,
                "path_points": route.path_points,
                "mop_path_points": route.mop_path_points,
                "map_index": route.map_index,
            }
        return None


class PlannedAreaImage(MapSnapshotImage):
    """Show which map or rooms the scheduler is requesting."""

    _attr_name = "Roborock Intelligent Cleaning planned area"

    def __init__(self, hass, entry):
        super().__init__(hass, entry, "planned_area", SIGNAL_PLANNED_AREA)

    @property
    def extra_state_attributes(self):
        if area := self.snapshot:
            return {
                "plan_key": area.plan_key,
                "floor": area.floor,
                "map_flag": area.map_flag,
                "map_revision": area.map_revision,
                "mode": area.mode,
                "segment_ids": list(area.segment_ids),
                "zones": [list(zone) for zone in area.zones],
                "scope": area.scope,
            }
        return None


class RemainingCoverageImage(MapSnapshotImage):
    """Show reported cleaning footprints and the remaining eligible floor."""

    _attr_name = "Roborock Intelligent Cleaning remaining coverage"

    def __init__(self, hass, entry):
        super().__init__(hass, entry, "coverage_preview", SIGNAL_REMAINING_COVERAGE)

    @property
    def extra_state_attributes(self):
        if preview := self.snapshot:
            return preview.attributes
        return None
