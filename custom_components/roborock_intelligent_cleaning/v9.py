"""Publish the optional V9 workflow's sensors and schedule actions."""

from asyncio import Lock
from pathlib import Path

import probatio as vol
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.event import TrackTemplate, async_track_template_result
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.template import Template
from homeassistant.util.dt import parse_datetime, utcnow
from homeassistant.util.yaml import load_yaml_dict

from .const import (
    CONF_V9_FLOOR,
    DEFAULT_MORNING_START,
    DOMAIN,
    LOGGER,
    SIGNAL_CLEANING_CYCLE,
    V9_EARLIEST_START_ID,
)
from .cycle import CONF_CYCLE, CleaningCycle

POSTPONE_ENTITY = "input_datetime.rr_postpone_until"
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
def register_schedule_actions(hass):
    lock = Lock()

    async def update_postponement(call):
        async with lock:
            helper = hass.states.get(POSTPONE_ENTITY)
            if helper is None or not (
                helper.attributes.get("has_date") and helper.attributes.get("has_time")
            ):
                raise HomeAssistantError("V9 postponement requires a date and time helper")

            until = 0
            if call.service == "postpone_next_run":
                forecast_id = er.async_get(hass).async_get_entity_id(
                    "sensor", DOMAIN, "rr_next_forecast"
                )
                sensor = hass.states.get(forecast_id) if forecast_id else None
                forecast = (sensor.attributes.get("forecast") or {}) if sensor else {}
                start = forecast.get("start", 0)
                if not start:
                    raise HomeAssistantError("There is no planned V9 cleaning run to postpone")
                # The helper can already include a press that the forecast hasn't reflected yet.
                base = max(
                    start, helper.attributes.get("timestamp", 0), int(utcnow().timestamp())
                )
                until = base + call.data["minutes"] * 60

            await hass.services.async_call(
                "input_datetime",
                "set_datetime",
                {"entity_id": POSTPONE_ENTITY, "timestamp": until},
                blocking=True,
                context=call.context,
            )

    hass.services.async_register(
        DOMAIN,
        "postpone_next_run",
        update_postponement,
        schema=vol.Schema({vol.Required("minutes"): vol.All(int, vol.Range(min=1))}),
    )
    hass.services.async_register(
        DOMAIN, "reset_postponement", update_postponement, schema=vol.Schema({})
    )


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
        V9Sensor(unique_id, definition, floor, entry, duid_slug)
        for unique_id, definition in definitions.items()
    ] + [CalendarForecast()]


class V9Sensor(SensorEntity):
    """Track a V9 state and its attributes with Home Assistant's template engine."""

    _attr_should_poll = False
    _attr_available = False

    def __init__(self, unique_id, definition, floor, entry, duid_slug):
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
        self._variables = {
            "floor": floor,
            "cycle_program": self._cycle_program,
            "default_morning_start": DEFAULT_MORNING_START.isoformat(),
        }
        self._entry = entry
        self._vacuum_registry_id = entry.runtime_data.registry_id
        self._duid_slug = duid_slug
        self._results = {}

    def _cycle_program(self, today, offset, helper_date):
        return CleaningCycle(self._entry.options.get(CONF_CYCLE, {})).program(
            today, offset, helper_date
        )

    def _entity_variables(self):
        registry = er.async_get(self.hass)
        vacuum = registry.async_get(self._vacuum_registry_id)
        native = {"vacuum": vacuum.entity_id if vacuum else "vacuum.rr_missing_vacuum"}
        for name, (domain, key) in NATIVE_KEYS.items():
            native[name] = (
                registry.async_get_entity_id(domain, "roborock", f"{key}_{self._duid_slug}")
                or f"{domain}.rr_missing_{key}"
            )
        morning_entity = registry.async_get_entity_id("time", DOMAIN, V9_EARLIEST_START_ID)
        return {
            "native": native,
            "morning_entity": morning_entity or f"time.{V9_EARLIEST_START_ID}",
        }

    async def async_added_to_hass(self):
        self._variables.update(self._entity_variables())
        self._templates = {
            Template(source, self.hass): field for field, source in self._fields.items()
        }
        self._tracker = async_track_template_result(
            self.hass,
            [TrackTemplate(template, self._variables) for template in self._templates],
            self._handle_updates,
        )
        self.async_on_remove(self._tracker.async_remove)
        if any("cycle_program(" in source for source in self._fields.values()):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    SIGNAL_CLEANING_CYCLE.format(self._entry.entry_id),
                    self._tracker.async_refresh,
                )
            )
        if any(
            "native." in source or "morning_entity" in source for source in self._fields.values()
        ):
            self.async_on_remove(
                self.hass.bus.async_listen(
                    er.EVENT_ENTITY_REGISTRY_UPDATED, self._refresh_entities
                )
            )
        self._tracker.async_refresh()

    @callback
    def _refresh_entities(self, _event):
        variables = self._variables | self._entity_variables()
        if variables != self._variables:
            self._variables.update(variables)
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
