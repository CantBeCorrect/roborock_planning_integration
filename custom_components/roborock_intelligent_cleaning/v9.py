"""Publish the optional V9 workflow's read-only sensors."""

from pathlib import Path

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.event import TrackTemplate, async_track_template_result
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.template import Template
from homeassistant.util.dt import parse_datetime
from homeassistant.util.yaml import load_yaml_dict

from .const import CONF_V9_FLOOR, DOMAIN, LOGGER

CALENDAR_EVENT = f"{DOMAIN}_v9_calendar_forecast"
CALENDAR_REFRESH_EVENT = f"{DOMAIN}_v9_refresh_calendar"
CALENDAR_ID = "rr_calendar_forecast"
CALENDAR_ATTRIBUTES = ("windows", "ai_key", "classes", "last_attempt", "updated")
SENSOR_IDS = (
    "rr_native_cleaning_observed",
    "rr_execution_status",
    "rr_dashboard_plan",
    "rr_today_program",
    "rr_cleaning_plan",
    "rr_next_forecast",
    "rr_live_remaining_minutes",
    "rr_live_expected_end",
    CALENDAR_ID,
)

# Native Roborock V1 registry keys, independent of user-facing entity names.
NATIVE_KEYS = {
    "cleaning": ("binary_sensor", "in_cleaning"),
    "status": ("sensor", "status"),
    "battery": ("sensor", "battery"),
    "progress": ("sensor", "clean_percent"),
    "cleaning_time": ("sensor", "cleaning_time"),
    "mode": ("select", "cleaning_mode"),
    "map": ("select", "selected_map"),
}


@callback
def active_legacy_sensors(hass):
    registry = er.async_get(hass)
    sources = entity_sources(hass)
    return any(
        registry.async_get_entity_id("sensor", "template", unique_id) in sources
        for unique_id in SENSOR_IDS
    )


async def async_v9_sensors(hass, entry):
    if not (floor := entry.options.get(CONF_V9_FLOOR)):
        return []
    if active_legacy_sensors(hass):
        LOGGER.error("Remove the old V9 template sensors before enabling V9 support")
        return []
    path = Path(__file__).with_name("v9_templates.yaml")
    definitions = await hass.async_add_executor_job(load_yaml_dict, path)
    duid_slug = entry.runtime_data.client.resolve().duid_slug

    registry = er.async_get(hass)
    for unique_id in SENSOR_IDS:
        legacy_id = registry.async_get_entity_id("sensor", "template", unique_id)
        if legacy_id and not registry.async_get_entity_id("sensor", DOMAIN, unique_id):
            legacy = registry.async_get(legacy_id)
            if legacy.config_entry_id is None:
                # Keep the entity ID, registry identity and user customizations.
                registry.async_update_entity_platform(
                    legacy_id, DOMAIN, new_config_entry_id=entry.entry_id
                )

    return [
        V9Sensor(unique_id, definition, floor, entry.runtime_data.registry_id, duid_slug)
        for unique_id, definition in definitions.items()
    ] + [CalendarForecast()]


class V9Sensor(SensorEntity):
    """Track a V9 state and its attributes with Home Assistant's template engine."""

    _attr_should_poll = False
    _attr_available = False

    def __init__(self, unique_id, definition, floor, vacuum_registry_id, duid_slug):
        self._attr_unique_id = unique_id
        self.entity_id = f"sensor.{unique_id}"
        self._attr_name = definition["name"]
        self._attr_native_unit_of_measurement = definition.get("unit_of_measurement")
        self._attr_device_class = definition.get("device_class")
        self._fields = {
            "state": definition["state"],
            **definition.get("attributes", {}),
        }
        if "availability" in definition:
            self._fields["availability"] = definition["availability"]
        self._variables = {"floor": floor}
        self._vacuum_registry_id = vacuum_registry_id
        self._duid_slug = duid_slug
        self._results = {}

    def _native_entities(self):
        registry = er.async_get(self.hass)
        vacuum = registry.async_get(self._vacuum_registry_id)
        native = {"vacuum": vacuum.entity_id if vacuum else "vacuum.rr_missing_vacuum"}
        for name, (domain, key) in NATIVE_KEYS.items():
            native[name] = (
                registry.async_get_entity_id(domain, "roborock", f"{key}_{self._duid_slug}")
                or f"{domain}.rr_missing_{key}"
            )
        return native

    async def async_added_to_hass(self):
        self._variables["native"] = self._native_entities()
        self._templates = {
            Template(source, self.hass): field for field, source in self._fields.items()
        }
        self._tracker = async_track_template_result(
            self.hass,
            [TrackTemplate(template, self._variables) for template in self._templates],
            self._handle_updates,
        )
        self.async_on_remove(self._tracker.async_remove)
        if any("native." in source for source in self._fields.values()):
            self.async_on_remove(
                self.hass.bus.async_listen(
                    er.EVENT_ENTITY_REGISTRY_UPDATED, self._refresh_native_entities
                )
            )
        self._tracker.async_refresh()

    @callback
    def _refresh_native_entities(self, _event):
        native = self._native_entities()
        if native != self._variables["native"]:
            self._variables["native"] = native
            self._tracker.async_refresh()

    @callback
    def _handle_updates(self, _event, updates):
        for update in updates:
            self._results[self._templates[update.template]] = update.result
        state = self._results.get("state")
        if self.device_class == SensorDeviceClass.TIMESTAMP and isinstance(state, str):
            state = parse_datetime(state)
        state_valid = not isinstance(state, TemplateError)
        self._attr_native_value = state if state_valid else None
        self._attr_available = state_valid and self._results.get("availability", True) is True
        self._attr_extra_state_attributes = {
            name: None if isinstance(result, TemplateError) else result
            for name, result in self._results.items()
            if name not in ("state", "availability")
        }
        self.async_write_ha_state()


class CalendarForecast(SensorEntity, RestoreEntity):
    """Restore the forecast calculated by the V9 calendar automation."""

    _attr_name = "RR Calendar forecast"
    _attr_unique_id = CALENDAR_ID
    _attr_should_poll = False

    def __init__(self):
        self.entity_id = f"sensor.{CALENDAR_ID}"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if (previous := await self.async_get_last_state()) is not None:
            self._attr_native_value = previous.state
            self._attr_extra_state_attributes = {
                key: previous.attributes[key]
                for key in CALENDAR_ATTRIBUTES
                if key in previous.attributes
            }
        self.async_on_remove(self.hass.bus.async_listen(CALENDAR_EVENT, self._update))
        if self.hass.is_running:
            self.hass.bus.async_fire(CALENDAR_REFRESH_EVENT)

    @callback
    def _update(self, event):
        data = event.data
        if data.get("status") not in ("AI", "rules", "unavailable") or not all(
            key in data for key in CALENDAR_ATTRIBUTES
        ):
            return
        self._attr_native_value = data["status"]
        self._attr_extra_state_attributes = {key: data[key] for key in CALENDAR_ATTRIBUTES}
        self.async_write_ha_state()
