"""Report the latest cached native record flag as a diagnostic."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

from .native import resolve, vacuum_entry
from .v9 import async_v9_sensors


async def async_setup_entry(hass, entry, async_add_entities):
    workflow_sensors = await async_v9_sensors(hass, entry)
    async_add_entities([LastRecord(entry), *workflow_sensors])


class LastRecord(SensorEntity):
    _attr_name = "Roborock Intelligent Cleaning last record"
    _attr_icon = "mdi:history"
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry):
        self._attr_unique_id = f"{entry.entry_id}_last_record"
        self.runtime = entry.runtime_data
        self.coordinator = None
        self._unsubscribe = None

    async def async_added_to_hass(self):
        registry_id = self.runtime.registry_id
        entity = vacuum_entry(self.hass, registry_id)
        native = self.hass.config_entries.async_get_entry(self.runtime.native_entry_id)
        if native is not None:
            self.async_on_remove(native.async_on_state_change(self._rebind))
        self.async_on_remove(
            async_track_state_change_event(self.hass, entity.entity_id, self._rebind)
        )
        self.async_on_remove(self._remove_listener)
        self._rebind()

    @callback
    def _remove_listener(self):
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    @callback
    def _rebind(self, _event=None):
        try:
            coordinator = resolve(self.hass, self.runtime.registry_id)
        except HomeAssistantError:
            coordinator = None
        if coordinator is not self.coordinator:
            self._remove_listener()
            self.coordinator = coordinator
            if coordinator is not None:
                self._unsubscribe = coordinator.async_add_listener(
                    self.async_write_ha_state
                )
            self.async_write_ha_state()

    @property
    def available(self):
        return self.coordinator is not None and self.coordinator.last_update_success

    @property
    def _record(self):
        if self.coordinator is None:
            return None
        summary = self.coordinator.properties_api.clean_summary
        record = summary.last_clean_record
        ids = summary.records
        if ids and record is not None and record.begin == max(ids):
            return record
        return None

    @property
    def native_value(self):
        record = self._record
        if record is None:
            return "unverified"
        if record.complete == 0 or record.error not in (0, None):
            return "reported_interrupted"
        if record.complete == 1 and record.error == 0:
            return "reported_complete"
        return "unverified"

    @property
    def extra_state_attributes(self):
        record = self._record
        attrs = {"diagnostic_only": True, "scope_verified": False}
        for field in (
            "begin",
            "end",
            "duration",
            "area",
            "complete",
            "finish_reason",
            "clean_type",
            "error",
        ):
            value = getattr(record, field, None)
            value = getattr(value, "value", value)
            if isinstance(value, (str, int, float, bool)):
                attrs[field] = value
        return attrs
